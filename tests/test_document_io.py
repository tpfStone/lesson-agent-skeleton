"""Self-authored engineering fixtures; no teacher materials or model calls."""
import io
import json
import struct
import zipfile
from xml.etree import ElementTree as ET

import pytest

from lesson_agent.contracts import digest
from lesson_agent.document_io import (
    CT, MAIN_TYPE, OFFICE, R, W, DocxAdapter, DocumentError,
    render_docx, render_json, render_markdown,
)
from lesson_agent.product_contracts import (
    Block, Blueprint, Conditions, Content, LearningEvidence, Objective,
    PatchOperation, ProductDelivery, ProductVersion, ReviewItem, ReviewReport, Route,
)


def package(body='<w:p><w:r><w:t>原文</w:t></w:r></w:p>', *, extras=None,
            document=None, main_type=MAIN_TYPE, root_target='word/document.xml',
            compression=zipfile.ZIP_DEFLATED):
    parts = {
        '[Content_Types].xml': f'<Types xmlns="{CT}"><Override PartName="/word/document.xml" ContentType="{main_type}"/></Types>',
        '_rels/.rels': f'<Relationships xmlns="{R}"><Relationship Id="rId1" Type="{OFFICE}" Target="{root_target}"/></Relationships>',
        'word/document.xml': document or f'<w:document xmlns:w="{W}" xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><w:body>{body}</w:body></w:document>',
    }
    parts.update(extras or {})
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=compression) as archive:
        for name, value in parts.items():
            archive.writestr(name, value)
    return stream.getvalue()


def parse(data, **limits):
    return DocxAdapter(limits).parse(data, '自主工程样例.docx', 'source-test')


def cell(value):
    return '<w:tc><w:p><w:r><w:t xml:space="preserve">' + value + '</w:t></w:r></w:p></w:tc>'


def test_exact_paragraph_whitespace_numbers_symbols_and_stable_locators():
    body = '<w:p><w:r><w:t xml:space="preserve">  01＋2 = ３  </w:t><w:tab/><w:t>后</w:t><w:br/><w:t>续</w:t><w:noBreakHyphen/><w:softHyphen/></w:r></w:p><w:p/>'
    data = package(body)
    first = parse(data)
    second = DocxAdapter().parse(data, '重命名.docx', 'different-source')
    assert first.blocks[0].text == '  01＋2 = ３  \t后\n续\u2011\u00ad'
    assert first.blocks[1].text == ''
    assert first.blocks == second.blocks
    assert first.locator_map['/blocks/0/text'].endswith('/w:p[1]')
    assert first.locator_map['/blocks/1/text'].endswith('/w:p[2]')
    assert first.blocks[0].source_locator == first.locator_map['/blocks/0']


def test_table_cells_keep_values_and_paragraph_boundaries():
    table = '<w:tbl><w:tr>' + cell(' 01 ') + '<w:tc><w:p/><w:p><w:r><w:t>第二段</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
    result = parse(package(table))
    assert result.blocks[0].rows == ((' 01 ', '\n第二段'),)
    assert result.locator_map['/blocks/0/rows/0/1'].endswith('/w:tr[1]/w:tc[2]')
    assert not result.losses


@pytest.mark.parametrize('xml,kind', [
    ('<w:drawing/>', 'images'), ('<w:pict/>', 'textboxes'),
    ('<m:oMath/>', 'equations'), ('<w:object/>', 'embedded_objects'),
    ('<w:ins><w:r><w:t>不可声称原文</w:t></w:r></w:ins>', 'revisions'),
    ('<w:del><w:r><w:delText>删除</w:delText></w:r></w:del>', 'revisions'),
    ('<w:commentReference/>', 'comments'), ('<w:unknown><w:t>隐含内容</w:t></w:unknown>', 'unknown_content'),
])
def test_unsupported_objects_are_reported_and_not_invented(xml, kind):
    result = parse(package('<w:p><w:r><w:t>保留</w:t>' + xml + '</w:r></w:p>'))
    assert result.blocks[0].text == '保留'
    assert any(item.startswith(kind + ' |') for item in result.losses)
    assert all('word/document.xml:' in item for item in result.losses)


def test_complex_table_does_not_receive_false_protection_map():
    table = '<w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr><w:p><w:r><w:t>受保护题目</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
    parsed = parse(package('<w:p><w:r><w:t>可定位</w:t></w:r></w:p>' + table))
    assert len(parsed.blocks) == 1
    assert any('complex_tables' in item for item in parsed.losses)
    assert not any('/w:tbl' in value for value in parsed.locator_map.values())


def test_external_links_are_inert_and_field_cache_explicit():
    body = '<w:p><w:hyperlink><w:r><w:t>显示文字</w:t></w:r></w:hyperlink><w:fldSimple w:instr="INCLUDETEXT https://example.invalid"><w:r><w:t>缓存</w:t></w:r></w:fldSimple></w:p>'
    parsed = parse(package(body, extras={
        'word/_rels/document.xml.rels': f'<Relationships xmlns="{R}"><Relationship Id="r1" Type="hyperlink" Target="https://example.invalid" TargetMode="External"/></Relationships>',
        'word/embeddings/object.bin': b'untrusted',
        'word/comments.xml': f'<w:comments xmlns:w="{W}"/>',
    }))
    assert parsed.blocks[0].text == '显示文字缓存'
    assert any('external_link' in item for item in parsed.losses)
    assert any('binary_part' in item for item in parsed.losses)
    assert any('auxiliary_text' in item for item in parsed.losses)
    assert any('fields' in item for item in parsed.losses)


@pytest.mark.parametrize('data,code', [
    (b'%PDF-1.0 fake', 'invalid_package'),
    (b'\xd0\xcf\x11\xe0' + b'encrypted package', 'invalid_package'),
    (b'PK\x03\x04malformed', 'invalid_package'),
])
def test_disguised_or_encrypted_files_fail(data, code):
    with pytest.raises(DocumentError, match=code):
        parse(data)


@pytest.mark.parametrize('extra,code', [
    ({'../outside.xml': b'<x/>'}, 'unsafe_path'),
    ({'/absolute.xml': b'<x/>'}, 'unsafe_path'),
    ({'word\\evil.xml': b'<x/>'}, 'unsafe_path'),
    ({'C:/evil.xml': b'<x/>'}, 'unsafe_path'),
    ({'word/./evil.xml': b'<x/>'}, 'unsafe_path'),
    ({'WORD/DOCUMENT.XML': b'<x/>'}, 'duplicate_entry'),
    ({'word/vbaProject.bin': b'vba'}, 'macro_package'),
])
def test_unsafe_package_entries_rejected(extra, code):
    data = package(extras=extra)
    # zipfile normalizes the platform separator while creating fixtures on Windows.
    if 'word\\evil.xml' in extra:
        data = data.replace(b'word/evil.xml', b'word\\evil.xml')
    with pytest.raises(DocumentError, match=code):
        parse(data)


def test_macro_type_rejected_even_without_macro_filename():
    with pytest.raises(DocumentError, match='macro_package'):
        parse(package(main_type='application/vnd.ms-word.document.macroEnabled.main+xml'))


@pytest.mark.parametrize('change', [
    {'main_type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml'},
    {'root_target': 'word/another.xml'},
    {'document': '<x/>'},
])
def test_true_ooxml_type_and_root_verified(change):
    with pytest.raises(DocumentError, match='not_docx'):
        parse(package(**change))


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-16', 'utf-32'])
def test_dtd_and_entities_rejected_before_parsing(encoding):
    attack = ('<?xml version="1.0" encoding="' + encoding + '"?>'
              '<!DOCTYPE w:document [<!ENTITY x "attack">]>'
              f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>')
    with pytest.raises(DocumentError, match='unsafe_xml'):
        parse(package(document=attack.encode(encoding)))


def test_unsafe_xml_in_unused_part_rejected():
    with pytest.raises(DocumentError, match='unsafe_xml'):
        parse(package(extras={'customXml/item1.xml': '<!DOCTYPE x [<!ENTITY e "attack">]><x>&e;</x>'}))


def test_limits_and_parse_time_are_enforced(monkeypatch):
    data = package()
    for limits, code in [({'max_bytes': 5}, 'file_too_large'), ({'max_entries': 2}, 'too_many_entries'),
                         ({'max_uncompressed': 5}, 'expanded_too_large'), ({'max_xml_bytes': 5}, 'xml_too_large'),
                         ({'max_xml_depth': 2}, 'xml_complexity'), ({'max_xml_elements': 1}, 'xml_complexity')]:
        with pytest.raises(DocumentError, match=code):
            parse(data, **limits)
    ticks = iter(range(1000))
    monkeypatch.setattr('lesson_agent.document_io.time.monotonic', lambda: next(ticks))
    with pytest.raises(DocumentError, match='parse_timeout'):
        parse(data, timeout=.1)


def test_compression_bomb_ratio_and_truncated_zip_rejected():
    with pytest.raises(DocumentError, match='compression_ratio'):
        parse(package(extras={'word/media/bomb.bin': b'0' * 1000000}))
    with pytest.raises(DocumentError, match='invalid_package'):
        parse(package()[:-10])


def test_corrupt_crc_unknown_xml_and_empty_unsupported_body():
    data = bytearray(package(compression=zipfile.ZIP_STORED))
    position = data.index('原文'.encode())
    data[position] ^= 1
    with pytest.raises(DocumentError, match='invalid_package'):
        parse(bytes(data))
    parsed = parse(package(extras={'customXml/item1.xml': '<custom>未纳入的资料</custom>'}))
    assert any('unknown_part' in loss for loss in parsed.losses)
    with pytest.raises(DocumentError, match='no_supported_content'):
        parse(package('<w:sdt><w:sdtContent><w:p/></w:sdtContent></w:sdt>'))


def test_revised_table_and_row_content_controls_are_not_simple_tables():
    for table in [
        '<w:tbl><w:tr><w:trPr><w:trPrChange/></w:trPr>' + cell('值') + '</w:tr></w:tbl>',
        '<w:tbl><w:tr>' + cell('值') + '<w:sdt/></w:tr></w:tbl>',
    ]:
        parsed = parse(package('<w:p/>' + table))
        assert len(parsed.blocks) == 1
        assert any('complex_tables' in loss for loss in parsed.losses)


def test_encrypted_bit_and_symlink_rejected():
    data = bytearray(package())
    central = data.index(b'PK\x01\x02')
    flags = struct.unpack_from('<H', data, central + 8)[0]
    struct.pack_into('<H', data, central + 8, flags | 1)
    with pytest.raises(DocumentError, match='encrypted_package'):
        parse(bytes(data))
    stream = io.BytesIO(package())
    with zipfile.ZipFile(stream, 'a') as archive:
        info = zipfile.ZipInfo('word/link')
        info.create_system = 3
        info.external_attr = 0o120777 << 16
        archive.writestr(info, '../../outside')
    with pytest.raises(DocumentError, match='unsafe_path'):
        parse(stream.getvalue())


def delivery_fixture():
    conditions = Conditions(subject='数学', grade='七年级', topic='分数比较', learner_information='总体情况待教师补充',
                            resources=('纸片',), requirements=('保留例题',), sources=({'text': '自建工程样例', 'status': 'unreviewed'},))
    block = Block(block_id='body-1', text='  01＋2  \t不能归一化\n第二行', teacher_action='展示比较任务',
                  student_task='写出比较理由', question='理由何时成立？', expected_output='理由与反例',
                  feedback='依据证据重做', support='提供分数条', minutes=45, goal_ids=('g1',), evidence_ids=('e1',))
    table = Block(block_id='table-1', kind='table', rows=(('值', '说明'), (' 01 ', '甲\n乙')))
    bp = Blueprint(goals=(Objective(goal_id='g1', description='比较分数', observable_performance='解释依据'),),
                   evidence=(LearningEvidence(evidence_id='e1', goal_ids=('g1',), task='比较两个分数', criterion='依据一致', feedback='解释错误后重做'),),
                   activities=(block,), assumptions=('蓝图假设甲',))
    content = Content(conditions=conditions, blueprint=bp, blocks=(block, table), assumptions=('尚无人数',), source_gaps=('课标原文未提供',))
    version = ProductVersion(version_id='v-child', run_id='r-test', parent_version_id='v-explicit-old',
                             content_hash=digest(content), constraint_hash='constraint', config_hash='config', content=content,
                             changes=(PatchOperation(path='/blocks/0/question', before='旧问', after=block.question, reason='要求说明依据', issue_ids=('i1',)),))
    report = ReviewReport(version_id=version.version_id, content_hash=version.content_hash, input_fingerprint='fingerprint',
                          items=(ReviewItem(rule_id='RULE-X', dimension='R3', verdict='undetermined', applicability_reason='资源相关',
                                            blocking=True, reason='缺少资源确认', target_paths=('/conditions/resources',), required_information=('纸片是否可用',)),), uncovered=('RULE-Y',))
    return ProductDelivery(run_id='r-test', version=version, route=Route(path='local_patch', reason_codes=('explicit-base',), input_fingerprint='fp'),
                           run_status='stopped', check_status='incomplete', model_mode='simulated', reports=(report,),
                           unresolved=('教师确认纸片是否可用',), stop_reason='missing-information')


def test_all_formats_use_frozen_delivery_and_preserve_necessary_information():
    delivery = delivery_fixture()
    before = delivery.model_dump_json()
    json_result = json.loads(render_json(delivery))
    assert json_result == delivery.model_dump(mode='json')
    markdown = render_markdown(delivery)
    docx = render_docx(delivery)
    assert docx == render_docx(delivery)
    parsed = parse(docx)
    plain = '\n'.join(block.text for block in parsed.blocks)
    for expected in ['分数比较', '七年级', '纸片', '保留例题', '展示比较任务', '写出比较理由', '依据证据重做',
                     '提供分数条', '解释依据', '依据一致', '解释错误后重做', '蓝图假设甲', '尚无人数',
                     '课标原文未提供', '旧问', '理由何时成立？', '要求说明依据', '缺少资源确认', '教师确认纸片是否可用']:
        assert expected in markdown
        assert expected in plain
    assert delivery.version.content_hash in markdown and delivery.version.content_hash in plain
    assert 'v-explicit-old' in plain
    assert 'not_reviewed' in plain and 'simulated' in plain
    assert any(block.text == delivery.version.content.blocks[0].text for block in parsed.blocks)
    assert any(block.rows == delivery.version.content.blocks[1].rows for block in parsed.blocks)
    assert not parsed.losses
    assert before == delivery.model_dump_json()
    with zipfile.ZipFile(io.BytesIO(docx)) as archive:
        assert set(archive.namelist()) == {'[Content_Types].xml', '_rels/.rels', 'word/document.xml', 'word/styles.xml', 'word/_rels/document.xml.rels'}
        for name in archive.namelist():
            ET.fromstring(archive.read(name))


def test_markdown_escapes_untrusted_html_and_document_export_has_no_active_fields():
    delivery = delivery_fixture()
    updated = delivery.version.content.model_copy(update={'blocks': (Block(block_id='untrusted', text='<script>alert(1)</script> [click](javascript:alert(1)) INCLUDETEXT'),)})
    version = delivery.version.model_copy(update={'content': updated, 'content_hash': digest(updated)})
    delivery = delivery.model_copy(update={'version': version})
    markdown = render_markdown(delivery)
    assert '<script>' not in markdown
    assert '&lt;script' in markdown
    with zipfile.ZipFile(io.BytesIO(render_docx(delivery))) as archive:
        root = ET.fromstring(archive.read('word/document.xml'))
        assert not root.findall('.//{' + W + '}fldSimple')
        assert not root.findall('.//{' + W + '}instrText')


def test_invalid_export_text_fails_without_silently_removing_it():
    delivery = delivery_fixture()
    delivery = delivery.model_copy(update={'unresolved': ('bad\x00text',)})
    with pytest.raises(DocumentError, match='invalid_export_text'):
        render_docx(delivery)


def test_partial_paragraph_or_cell_has_no_false_exact_text_mapping():
    parsed = parse(package('<w:p><w:r><w:t>原文</w:t><w:drawing><w:txbxContent/></w:drawing></w:r></w:p>'))
    assert parsed.blocks[0].text == '原文'
    assert '/blocks/0' in parsed.locator_map
    assert '/blocks/0/text' not in parsed.locator_map
    assert any('textboxes' in loss for loss in parsed.losses)
    table = '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>可见</w:t><w:object/></w:r></w:p></w:tc></w:tr></w:tbl>'
    parsed = parse(package(table))
    assert '/blocks/0/rows/0/0' not in parsed.locator_map


def test_automatic_numbering_is_reported_and_never_invented():
    parsed = parse(package('<w:p><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>题目</w:t></w:r></w:p>'))
    assert parsed.blocks[0].text == '题目'
    assert any('automatic_numbering' in loss for loss in parsed.losses)
    assert '/blocks/0/text' not in parsed.locator_map


def test_block_limit_accepts_exact_count_with_section_properties():
    parsed = parse(package('<w:p/><w:sectPr/>'), max_blocks=1)
    assert len(parsed.blocks) == 1


def test_docx_export_preserves_cr_crlf_and_mixed_whitespace_everywhere():
    delivery = delivery_fixture()
    exact = '  A\rB\r\nC\nD\t 01＋２ '
    table = (('A\rB', 'C\r\nD'), ('\r', '  \t\r\n'))
    content = delivery.version.content.model_copy(update={
        'blocks': (Block(block_id='cr-text', kind='paragraph', text=exact, teacher_action='教师\r活动'),
                   Block(block_id='cr-table', kind='table', rows=table)),
        'assumptions': ('假设\r说明',),
    })
    version = delivery.version.model_copy(update={'content': content, 'content_hash': digest(content)})
    delivery = delivery.model_copy(update={'version': version, 'unresolved': ('复核\r事项',)})
    data = render_docx(delivery)
    parsed = parse(data)
    assert any(block.text == exact for block in parsed.blocks)
    assert any(block.rows == table for block in parsed.blocks)
    assert any('教师\r活动' in block.text for block in parsed.blocks)
    assert any('假设\r说明' in block.text for block in parsed.blocks)
    assert any('复核\r事项' in block.text for block in parsed.blocks)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        xml = archive.read('word/document.xml')
        assert b'&#13;' in xml
        assert b'\r' not in xml


@pytest.mark.parametrize('wrapper', ['sdt', 'customXml'])
def test_table_row_wrappers_cannot_leave_a_falsely_complete_table(wrapper):
    table = '<w:tbl><w:tr>' + cell('kept') + '</w:tr><w:' + wrapper + '>'
    if wrapper == 'sdt':
        table += '<w:sdtContent>'
    table += '<w:tr>' + cell('omitted but protected') + '</w:tr>'
    if wrapper == 'sdt':
        table += '</w:sdtContent>'
    table += '</w:' + wrapper + '></w:tbl>'
    parsed = parse(package(table + '<w:p><w:r><w:t>其它可改段落</w:t></w:r></w:p>'))
    assert len(parsed.blocks) == 1
    assert parsed.blocks[0].text == '其它可改段落'
    assert any('complex_tables' in loss for loss in parsed.losses)
    assert all('/w:tbl' not in source for source in parsed.locator_map.values())
    with pytest.raises(DocumentError, match='no_supported_content'):
        parse(package(table))
