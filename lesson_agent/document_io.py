"""Bounded, inert DOCX ingestion and exports of one frozen product delivery.

Only plain paragraphs and rectangular, unmerged tables have precise text maps.
Unsupported objects are reported, never interpreted or fetched. No model calls.
"""
from __future__ import annotations

import hashlib
import html
import io
import json
import re
import time
import zipfile
import zlib
from collections.abc import Iterator, Mapping
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

from .product_contracts import Block, ProductDelivery, ParsedDocument

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
DEFAULT_LIMITS = {
    "max_bytes": 10 * 1024 * 1024,
    "max_uncompressed": 40 * 1024 * 1024,
    "max_entries": 2000,
    "timeout": 5.0,
    "max_ratio": 100,
    "max_xml_bytes": 8 * 1024 * 1024,
    "max_xml_depth": 128,
    "max_xml_elements": 200000,
    "max_blocks": 1000,
}


class DocumentError(ValueError):
    """An import failed; the original file must not be marked parsed."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _w(name: str) -> str:
    return f"{{{W}}}{name}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class DocxAdapter:
    def __init__(self, limits: Mapping[str, int | float] | None = None):
        self.limits = dict(DEFAULT_LIMITS)
        if limits:
            if set(limits) - set(DEFAULT_LIMITS):
                raise ValueError("未知 DOCX 限制参数")
            self.limits.update(limits)
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0
               or v == float("inf") or v != v for v in self.limits.values()):
            raise ValueError("DOCX 限制必须为有限正数")

    def parse(self, data: bytes, filename: str, source_id: str) -> ParsedDocument:
        started = time.monotonic()

        def tick():
            if time.monotonic() - started > self.limits["timeout"]:
                raise DocumentError("parse_timeout", "解析超过配置时限")

        if not filename.lower().endswith(".docx"):
            raise DocumentError("unsupported_type", "首版仅支持 DOCX 文件")
        if not isinstance(data, bytes) or not data.startswith(b"PK\x03\x04"):
            raise DocumentError("invalid_package", "不是未加密的 DOCX ZIP 文件")
        if len(data) > self.limits["max_bytes"]:
            raise DocumentError("file_too_large", "上传文件超过配置上限")
        if not source_id:
            raise DocumentError("missing_source", "必须提供原件标识")
        try:
            return self._parse(data, filename, source_id, tick)
        except DocumentError:
            raise
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError,
                ET.ParseError, UnicodeError, OverflowError, LookupError, zlib.error) as error:
            raise DocumentError("invalid_package", "DOCX 压缩结构或 XML 无效") from error

    def _xml(self, raw: bytes, tick) -> ET.Element:
        if len(raw) > self.limits["max_xml_bytes"]:
            raise DocumentError("xml_too_large", "XML 部件超过配置上限")
        # Removing NUL also catches UTF-16/32 declarations before any parser runs.
        if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw.replace(b"\x00", b""), re.I):
            raise DocumentError("unsafe_xml", "不接受 DTD 或 ENTITY 声明")
        parser = ET.XMLPullParser(events=("start", "end"))
        root = None
        depth = count = 0
        for start in range(0, len(raw), 16384):
            tick()
            parser.feed(raw[start:start + 16384])
            for event, element in parser.read_events():
                if event == "start":
                    if root is None:
                        root = element
                    depth += 1
                    count += 1
                    if depth > self.limits["max_xml_depth"] or count > self.limits["max_xml_elements"]:
                        raise DocumentError("xml_complexity", "XML 结构复杂度超过配置上限")
                else:
                    depth -= 1
        parser.close()
        tick()
        if root is None:
            raise DocumentError("invalid_xml", "XML 部件为空")
        return root

    def _parse(self, data, filename, source_id, tick):
        trees: dict[str, ET.Element] = {}
        names: set[str] = set()
        losses: list[str] = []
        support = {
            "paragraphs": "supported_exact_text",
            "simple_tables": "supported_exact_cell_values",
            "images": "unsupported_no_ocr",
            "equations": "unsupported",
            "textboxes": "unsupported",
            "complex_tables": "unsupported",
            "comments": "unsupported",
            "revisions": "unsupported_not_accepted_or_rejected",
            "headers_footers": "unsupported",
            "hyperlinks": "display_text_only_never_followed",
            "embedded_objects": "unsupported_never_executed",
            "fields": "cached_display_only_never_evaluated",
            "formatting": "not_preserved_in_normalized_content",
            "automatic_numbering": "unsupported_no_invented_number_labels",
            "unknown_content": "unsupported_reported_by_locator",
        }

        def loss(kind, locator, reason):
            losses.append(f"{kind} | {locator} | {reason}")

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            infos = archive.infolist()
            if len(infos) > self.limits["max_entries"]:
                raise DocumentError("too_many_entries", "压缩条目数超过配置上限")
            total = 0
            for info in infos:
                tick()
                # ZipInfo normalizes backslashes on Windows and truncates NULs.
                # Validate the original central-directory name before that cleanup.
                name = info.orig_filename
                path = PurePosixPath(name)
                if (not name or "\\" in name or "\x00" in name or ":" in name
                        or name.startswith("/") or any(p in (".", "..", "") for p in name.rstrip("/").split("/"))
                        or path.is_absolute() or (info.external_attr >> 16) & 0o170000 == 0o120000):
                    raise DocumentError("unsafe_path", "压缩包包含不安全路径或符号链接")
                if name.casefold() in names:
                    raise DocumentError("duplicate_entry", "压缩包存在重复或歧义条目")
                names.add(name.casefold())
                if info.flag_bits & 1:
                    raise DocumentError("encrypted_package", "不支持加密压缩条目")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise DocumentError("unsupported_compression", "不支持该压缩算法")
                if "vba" in name.lower() or name.lower().endswith((".docm", ".dotm")):
                    raise DocumentError("macro_package", "不接受包含宏的文档")
                total += info.file_size
                if total > self.limits["max_uncompressed"]:
                    raise DocumentError("expanded_too_large", "展开总大小超过配置上限")
                if info.file_size > max(1, info.compress_size) * self.limits["max_ratio"]:
                    raise DocumentError("compression_ratio", "异常压缩比例")
            total_read = 0
            for info in infos:
                tick()
                pieces = []
                size = 0
                with archive.open(info) as member:
                    while chunk := member.read(65536):
                        tick()
                        size += len(chunk)
                        total_read += len(chunk)
                        if total_read > self.limits["max_uncompressed"] or size > info.file_size:
                            raise DocumentError("expanded_too_large", "实际展开大小超过配置上限")
                        if info.filename.lower().endswith((".xml", ".rels")):
                            if size > self.limits["max_xml_bytes"]:
                                raise DocumentError("xml_too_large", "XML 部件超过配置上限")
                            pieces.append(chunk)
                if info.filename.lower().endswith((".xml", ".rels")):
                    trees[info.filename] = self._xml(b"".join(pieces), tick)
                elif not info.is_dir():
                    loss("binary_part", info.filename, "二进制部件未读取为教学内容，不执行")

        content_types = trees.get("[Content_Types].xml")
        rels = trees.get("_rels/.rels")
        document = trees.get("word/document.xml")
        if content_types is None or content_types.tag != f"{{{CT}}}Types" or rels is None or rels.tag != f"{{{R}}}Relationships" or document is None:
            raise DocumentError("not_docx", "缺少 DOCX 必要的 OOXML 类型和关系")
        for node in content_types:
            kind = node.get("ContentType", "").lower()
            if "macroenabled" in kind or "vba" in kind:
                raise DocumentError("macro_package", "不接受启用宏的内容类型")
        overrides = [node for node in content_types if node.tag == f"{{{CT}}}Override" and node.get("PartName") == "/word/document.xml"]
        office_rels = [node for node in rels if node.tag == f"{{{R}}}Relationship" and node.get("Type") == OFFICE]
        if (len(overrides) != 1 or overrides[0].get("ContentType") != MAIN_TYPE
                or len(office_rels) != 1 or office_rels[0].get("Target") not in ("word/document.xml", "/word/document.xml")
                or office_rels[0].get("TargetMode", "Internal") != "Internal"
                or document.tag != _w("document")):
            raise DocumentError("not_docx", "真实格式不是受支持的 DOCX 普通文档")
        for name, tree in trees.items():
            tick()
            if name.endswith(".rels"):
                for index, rel in enumerate(tree, 1):
                    if rel.get("TargetMode") == "External":
                        loss("external_link", f"{name}:relationship[{index}]", "外部关系已隔离，从未访问其目标")
                    if "vba" in rel.get("Type", "").lower():
                        raise DocumentError("macro_package", "不接受 VBA 关系")
            if re.match(r"word/(?:header|footer|comments|footnotes|endnotes)", name):
                loss("auxiliary_text", name, "正文以外的内容未纳入规范化稿")
            elif name.startswith("customXml/") or name.startswith("word/embeddings/"):
                loss("unknown_part", name, "自定义或嵌入 XML 不纳入正文且不执行")
        bodies = document.findall(_w("body"))
        if len(bodies) != 1:
            raise DocumentError("invalid_body", "DOCX 必须包含唯一正文")

        omitted = {
            "drawing": ("images", "图片或图形未提取文字"),
            "pict": ("textboxes", "旧式图片或文本框未提取"),
            "txbxContent": ("textboxes", "文本框内容未提取"),
            "object": ("embedded_objects", "嵌入对象未执行或提取"),
            "oMath": ("equations", "公式未提取"),
            "oMathPara": ("equations", "公式未提取"),
            "ins": ("revisions", "修订插入内容未自动接受"),
            "del": ("revisions", "修订删除内容未自动接受或恢复"),
            "moveFrom": ("revisions", "移动修订未解释"),
            "moveTo": ("revisions", "移动修订未解释"),
            "sdt": ("content_controls", "内容控件未提取"),
            "altChunk": ("embedded_objects", "嵌入文档未载入"),
            "subDoc": ("embedded_objects", "子文档未载入"),
        }
        ignored = {"pPr", "rPr", "tblPr", "tblGrid", "trPr", "tcPr", "sectPr", "bookmarkStart", "bookmarkEnd", "proofErr", "lastRenderedPageBreak", "permStart", "permEnd"}

        def children(node, locator):
            counts = {}
            for child in node:
                tag = _local(child.tag)
                counts[tag] = counts.get(tag, 0) + 1
                yield child, f"{locator}/w:{tag}[{counts[tag]}]"

        def paragraph_text(node, locator):
            output = []
            for child, where in children(node, locator):
                tick()
                tag = _local(child.tag)
                if tag in omitted:
                    kind, reason = omitted[tag]
                    loss(kind, where, reason)
                    for descendant in child.iter():
                        descendant_tag = _local(descendant.tag)
                        if descendant is not child and descendant_tag in omitted:
                            nested_kind, nested_reason = omitted[descendant_tag]
                            loss(nested_kind, where + f"//{descendant_tag}", nested_reason)
                elif child.tag == _w("t"):
                    output.append(child.text or "")
                elif child.tag == _w("tab"):
                    output.append("\t")
                elif child.tag in (_w("br"), _w("cr")):
                    output.append("\n")
                    if child.get(_w("type")) in ("page", "column"):
                        loss("layout_break", where, "分页或分栏符以换行保存")
                elif child.tag == _w("noBreakHyphen"):
                    output.append("\u2011")
                elif child.tag == _w("softHyphen"):
                    output.append("\u00ad")
                elif tag in {"commentRangeStart", "commentRangeEnd", "commentReference"}:
                    loss("comments", where, "批注内容与范围不纳入规范化稿")
                elif tag in {"fldChar", "instrText", "fldSimple"}:
                    loss("fields", where, "文档域不执行，仅保留现存显示文字，可能过期")
                    if tag == "fldSimple":
                        output.append(paragraph_text(child, where))
                elif tag in ignored:
                    # Property changes are still material unsupported revisions.
                    for descendant in child.iter():
                        if _local(descendant.tag).endswith("Change"):
                            loss("revisions", where, "属性修订未接受或还原")
                        if descendant.tag == _w("numPr"):
                            loss("automatic_numbering", where, "自动编号标签未物化为原文")
                elif child.tag in (_w("r"), _w("hyperlink")):
                    output.append(paragraph_text(child, where))
                else:
                    loss("unknown_content", where, f"未支持元素 {tag} 未提取")
            return "".join(output)

        blocks = []
        locator_map = {}
        sha = hashlib.sha256(data).hexdigest()
        body_locator = "word/document.xml:/w:document/w:body"
        for element, locator in children(bodies[0], body_locator):
            tick()
            if element.tag in (_w("p"), _w("tbl")) and len(blocks) >= self.limits["max_blocks"]:
                raise DocumentError("too_many_blocks", "正文块数超过配置上限")
            block_id = "docx_" + hashlib.sha256(f"{sha}:{locator}".encode()).hexdigest()[:24]
            pointer = f"/blocks/{len(blocks)}"
            if element.tag == _w("p"):
                loss_count = len(losses)
                text = paragraph_text(element, locator)
                if len(text) > 16000:
                    raise DocumentError("paragraph_too_large", "段落超过 16000 字符，未截断")
                blocks.append(Block(block_id=block_id, kind="paragraph", text=text, source_locator=locator))
                if len(losses) == loss_count:
                    locator_map[pointer + "/text"] = locator
            elif element.tag == _w("tbl"):
                complex_tags = {"gridSpan", "vMerge", "hMerge", "gridBefore", "gridAfter", "cellIns", "cellDel", "cellMerge"}
                complex_table = any(_local(n.tag) in complex_tags or n.tag == _w("tbl") and n is not element for n in element.iter())
                rows = element.findall(_w("tr"))
                # Row-level controls/custom XML can hide entire rows from a direct
                # tr scan. Do not turn the remaining rows into a falsely complete
                # table: omit the whole unsupported container and report its loss.
                complex_table = complex_table or any(
                    child.tag not in (_w("tr"), _w("tblPr"), _w("tblGrid")) for child in element
                ) or any(
                    child.tag not in (_w("tc"), _w("trPr")) for row in rows for child in row
                ) or any(_local(node.tag).endswith("Change") for node in element.iter())
                widths = [len(row.findall(_w("tc"))) for row in rows]
                if complex_table or not widths or not widths[0] or len(set(widths)) != 1:
                    loss("complex_tables", locator, "合并、嵌套或非矩形表格未提取；保护要求需教师定位原件")
                    continue
                values = []
                pending_map = {}
                for ri, row in enumerate(rows):
                    cells = []
                    for ci, cell in enumerate(row.findall(_w("tc"))):
                        cell_locator = f"{locator}/w:tr[{ri + 1}]/w:tc[{ci + 1}]"
                        loss_count = len(losses)
                        parts = []
                        for child, where in children(cell, cell_locator):
                            if child.tag == _w("p"):
                                parts.append(paragraph_text(child, where))
                            elif _local(child.tag) not in ignored:
                                loss("unknown_content", where, "单元格内非段落内容未提取")
                        cells.append("\n".join(parts))
                        if len(losses) == loss_count:
                            pending_map[f"{pointer}/rows/{ri}/{ci}"] = cell_locator
                    values.append(tuple(cells))
                blocks.append(Block(block_id=block_id, kind="table", rows=tuple(values), source_locator=locator))
                locator_map.update(pending_map)
                for child, where in children(element, locator):
                    if child.tag not in (_w("tr"), _w("tblPr"), _w("tblGrid")):
                        loss("unknown_content", where, "表格的非行内容未提取")
            elif _local(element.tag) not in ignored:
                kind, reason = omitted.get(_local(element.tag), ("unknown_content", "未支持的正文元素未提取"))
                loss(kind, locator, reason)
                continue
            else:
                continue
            locator_map[pointer] = locator
        tick()
        if not blocks:
            raise DocumentError("no_supported_content", "没有可解析的普通段落或简单表格")
        return ParsedDocument(source_id=source_id, filename=filename, sha256=sha,
                              blocks=tuple(blocks), losses=tuple(losses), support=support,
                              locator_map=locator_map)


def render_json(delivery: ProductDelivery) -> bytes:
    return (delivery.model_dump_json(indent=2) + "\n").encode("utf-8")


def _value(value) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _sections(delivery: ProductDelivery) -> Iterator[tuple[str, object]]:
    """A shared presentation stream with every semantically meaningful field."""
    version = delivery.version
    content = version.content
    yield "title", content.conditions.topic + " 教案"
    yield "p", "本教案包含教学条件、设计与正文、实际修改及复核事项。请结合检查状态和教师确认状态使用。"
    yield "h", "版本与状态"
    for key, value in delivery.model_dump(mode="json").items():
        if key not in {"version", "reports", "unresolved"}:
            yield "p", f"{key}: {_value(value)}"
    for key, value in version.model_dump(mode="json").items():
        if key not in {"content", "changes", "schema_version"}:
            yield "p", f"{key}: {_value(value)}"
    yield "h", "教学条件"
    for key, value in content.conditions.model_dump(mode="json").items():
        if key != "schema_version":
            yield "p", f"{key}: {_value(value)}"
    yield "h", "设计蓝图"
    if content.blueprint is None:
        yield "p", "未提供蓝图"
    else:
        bp = content.blueprint
        for goal in bp.goals:
            yield "p", "目标 " + _value(goal.model_dump(mode="json", exclude={"schema_version"}))
        for evidence in bp.evidence:
            yield "p", "学习证据 " + _value(evidence.model_dump(mode="json", exclude={"schema_version"}))
        for block in bp.activities:
            yield from _block_sections(block)
        for assumption in bp.assumptions:
            yield "p", "蓝图假设: " + assumption
    yield "h", "教学正文"
    for block in content.blocks:
        yield from _block_sections(block)
    yield "h", "假设与资料缺口"
    for value in content.assumptions:
        yield "p", "假设: " + value
    for value in content.source_gaps:
        yield "p", "资料缺口: " + value
    if not content.assumptions and not content.source_gaps:
        yield "p", "无已记录项目"
    yield "h", "实际修改"
    if not version.changes:
        yield "p", "无已记录修改"
    for change in version.changes:
        for key, value in change.model_dump(mode="json").items():
            if key != "schema_version":
                yield "p", f"{key}: {_value(value)}"
    yield "h", "检查结果与复核事项"
    for report in delivery.reports:
        for key, value in report.model_dump(mode="json").items():
            if key not in {"items", "schema_version"}:
                yield "p", f"{key}: {_value(value)}"
        for item in report.items:
            yield "p", _value(item.model_dump(mode="json", exclude={"schema_version"}))
    if not delivery.reports:
        yield "p", "没有检查报告，不表示检查通过"
    for unresolved in delivery.unresolved:
        yield "p", "待复核: " + unresolved
    if not delivery.unresolved:
        yield "p", "无已记录待复核项目；教师确认状态以版本状态为准"


def _block_sections(block: Block):
    yield "sub", block.block_id
    if block.text:
        yield "p", block.text
    if block.rows:
        yield "table", block.rows
    labels = {"teacher_action": "教师活动", "student_task": "学生任务", "question": "提问", "expected_output": "预期产出", "feedback": "反馈", "support": "支架"}
    for key, value in block.model_dump(mode="json").items():
        if key in {"schema_version", "text", "rows", "block_id"}:
            continue
        yield "p", f"{labels.get(key, key)}: {_value(value)}"


def _markdown_text(value: object) -> str:
    return re.sub(r"([\\`*_{}\[\]()#+.!|>-])", r"\\\1", html.escape(str(value), quote=False))


def render_markdown(delivery: ProductDelivery) -> str:
    sections = []
    for kind, value in _sections(delivery):
        if kind == "table":
            rows = list(value)
            width = max(map(len, rows), default=0)
            # Neutral generated headers do not reinterpret a source row as its heading.
            sections.append("| " + " | ".join(f"列 {i + 1}" for i in range(width)) + " |\n"
                            + "| " + " | ".join("---" for _ in range(width)) + " |\n"
                            + "\n".join("| " + " | ".join(_markdown_text(cell).replace("\n", "<br>") for cell in row) + " |" for row in rows))
        else:
            prefix = {"title": "# ", "h": "## ", "sub": "### ", "p": ""}[kind]
            sections.append(prefix + _markdown_text(value))
    return "\n\n".join(sections) + "\n"


def _paragraph(parent, value: str, style: str | None = None):
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", value):
        raise DocumentError("invalid_export_text", "正文包含 XML 不支持字符，未静默删除")
    paragraph = ET.SubElement(parent, _w("p"))
    if style:
        properties = ET.SubElement(paragraph, _w("pPr"))
        ET.SubElement(properties, _w("pStyle"), {_w("val"): style})
    run = ET.SubElement(paragraph, _w("r"))
    for token in re.split("([\n\t])", value):
        if token == "\n":
            ET.SubElement(run, _w("br"))
        elif token == "\t":
            ET.SubElement(run, _w("tab"))
        elif token:
            ET.SubElement(run, _w("t"), {XML_SPACE: "preserve"}).text = token
    return paragraph


def _xml_bytes(element: ET.Element) -> bytes:
    # XML normalizes literal CR/CRLF before delivering text to readers. Character
    # references are exempt, so preserve source CR without changing its value.
    return ET.tostring(element, encoding="utf-8", xml_declaration=True).replace(b"\r", b"&#13;")


def render_docx(delivery: ProductDelivery) -> bytes:
    """Deterministic OOXML with no macros, relationships to external data or fields."""
    document = ET.Element(_w("document"))
    body = ET.SubElement(document, _w("body"))
    for kind, value in _sections(delivery):
        if kind != "table":
            _paragraph(body, str(value), {"title": "Title", "h": "Heading1", "sub": "Heading2"}.get(kind))
            continue
        table = ET.SubElement(body, _w("tbl"))
        properties = ET.SubElement(table, _w("tblPr"))
        ET.SubElement(properties, _w("tblW"), {_w("w"): "5000", _w("type"): "pct"})
        borders = ET.SubElement(properties, _w("tblBorders"))
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            ET.SubElement(borders, _w(side), {_w("val"): "single", _w("sz"): "4", _w("color"): "D9D9D9"})
        margins = ET.SubElement(properties, _w("tblCellMar"))
        for side in ("top", "left", "bottom", "right"):
            ET.SubElement(margins, _w(side), {_w("w"): "100", _w("type"): "dxa"})
        grid = ET.SubElement(table, _w("tblGrid"))
        width = max(map(len, value), default=1)
        for _ in range(width):
            ET.SubElement(grid, _w("gridCol"), {_w("w"): str(9360 // width)})
        for row_value in value:
            row = ET.SubElement(table, _w("tr"))
            for cell_value in row_value:
                cell = ET.SubElement(row, _w("tc"))
                props = ET.SubElement(cell, _w("tcPr"))
                ET.SubElement(props, _w("tcW"), {_w("w"): str(9360 // width), _w("type"): "dxa"})
                ET.SubElement(props, _w("vAlign"), {_w("val"): "center"})
                _paragraph(cell, cell_value)
        _paragraph(body, "")
    section = ET.SubElement(body, _w("sectPr"))
    ET.SubElement(section, _w("pgSz"), {_w("w"): "11906", _w("h"): "16838"})
    ET.SubElement(section, _w("pgMar"), {_w("top"): "1134", _w("bottom"): "1134", _w("left"): "1273", _w("right"): "1273"})
    styles = ET.Element(_w("styles"))
    for name, size in (("Normal", "22"), ("Title", "36"), ("Heading1", "28"), ("Heading2", "24")):
        style = ET.SubElement(styles, _w("style"), {_w("type"): "paragraph", _w("styleId"): name})
        ET.SubElement(style, _w("name"), {_w("val"): name})
        if name != "Normal":
            ET.SubElement(style, _w("basedOn"), {_w("val"): "Normal"})
        props = ET.SubElement(style, _w("pPr"))
        ET.SubElement(props, _w("spacing"), {_w("after"): "120", _w("line"): "300", _w("lineRule"): "auto"})
        if name != "Normal":
            ET.SubElement(props, _w("keepNext"))
        runs = ET.SubElement(style, _w("rPr"))
        ET.SubElement(runs, _w("rFonts"), {_w("ascii"): "Aptos", _w("hAnsi"): "Aptos", _w("eastAsia"): "Microsoft YaHei"})
        ET.SubElement(runs, _w("color"), {_w("val"): "000000"})
        ET.SubElement(runs, _w("sz"), {_w("val"): size})
        if name.startswith("Heading"):
            ET.SubElement(runs, _w("b"))
    types = ET.Element(f"{{{CT}}}Types")
    ET.SubElement(types, f"{{{CT}}}Default", Extension="rels", ContentType="application/vnd.openxmlformats-package.relationships+xml")
    ET.SubElement(types, f"{{{CT}}}Default", Extension="xml", ContentType="application/xml")
    ET.SubElement(types, f"{{{CT}}}Override", PartName="/word/document.xml", ContentType=MAIN_TYPE)
    ET.SubElement(types, f"{{{CT}}}Override", PartName="/word/styles.xml", ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml")
    package_rels = ET.Element(f"{{{R}}}Relationships")
    ET.SubElement(package_rels, f"{{{R}}}Relationship", Id="rId1", Type=OFFICE, Target="word/document.xml")
    doc_rels = ET.Element(f"{{{R}}}Relationships")
    ET.SubElement(doc_rels, f"{{{R}}}Relationship", Id="rId1", Type=OFFICE.rsplit("/", 1)[0] + "/styles", Target="styles.xml")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, root in (("[Content_Types].xml", types), ("_rels/.rels", package_rels),
                           ("word/document.xml", document), ("word/styles.xml", styles),
                           ("word/_rels/document.xml.rels", doc_rels)):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, _xml_bytes(root))
    return output.getvalue()
