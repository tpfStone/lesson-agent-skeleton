"""Optional Windows headless Chromium smoke; isolated profile and synthetic identity only."""
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit
import uuid
import zipfile
import httpx
import websockets


async def main():
    output=Path("runtime/browser").resolve()
    output.mkdir(parents=True,exist_ok=True)
    server=None
    process=None
    api=None
    port=8000
    try:
        if "--launch-server" in sys.argv:
            sys.path.insert(0,str(Path(__file__).resolve().parent.parent))
            from lesson_agent.product_service import ProductService
            service=ProductService(output/"web-host.sqlite3")
            (output/"test-token.txt").write_text(service.store.issue_token("browser-test-"+uuid.uuid4().hex),encoding="utf-8")
            port=8001
            server=subprocess.Popen([sys.executable,"-m","lesson_agent.server","--db",str(output/"web-host.sqlite3"),"serve","--port",str(port)],
                creationflags=subprocess.CREATE_NO_WINDOW,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        executable=Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
        process=subprocess.Popen([str(executable),"--headless=new","--disable-gpu","--disable-background-networking","--disable-extensions","--disable-sync","--no-first-run","--no-default-browser-check",
            "--remote-debugging-port=9223",f"--user-data-dir={output/'chrome-profile'}","about:blank"],
            creationflags=subprocess.CREATE_NO_WINDOW,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for _ in range(20):
            try:
                pages=httpx.get("http://127.0.0.1:9223/json",timeout=1,trust_env=False).json()
                if pages: break
            except Exception: pass
            await asyncio.sleep(.2)
        else: raise RuntimeError("isolated headless browser did not start")
        async with websockets.connect(pages[0]["webSocketDebuggerUrl"],max_size=10*1024*1024) as ws:
            sequence=0
            errors=[]
            page_requests=[]
            checks=[]
            screenshots=[]
            verified_runs=[]
            async def call(method,params=None):
                nonlocal sequence
                sequence+=1
                current=sequence
                await ws.send(json.dumps({"id":current,"method":method,"params":params or {}}))
                while True:
                    value=json.loads(await ws.recv())
                    if value.get("method")=="Runtime.exceptionThrown": errors.append(value["params"])
                    if value.get("method")=="Network.requestWillBeSent":
                        address=urlsplit(value["params"]["request"]["url"])
                        if address.scheme in {"http","https"}: page_requests.append(address.hostname)
                    if value.get("id")==current:
                        if "error" in value: raise RuntimeError(value["error"])
                        return value.get("result",{})
            async def js(expression):
                value=await call("Runtime.evaluate",{"expression":expression,"returnByValue":True,"awaitPromise":True})
                if "exceptionDetails" in value: raise RuntimeError(value["exceptionDetails"])
                return value.get("result",{}).get("value")
            async def screenshot(name):
                shot=await call("Page.captureScreenshot",{"format":"png"})
                (output/name).write_bytes(base64.b64decode(shot["data"]))
                screenshots.append(name)
            async def click(selector):
                # Use actual mouse events against an observed, visible DOM node.
                # This also catches a hidden/disabled/covered control.
                point=await js("(()=>{const n=document.querySelector("+json.dumps(selector)+");if(!n)throw Error('missing control');n.scrollIntoView({block:'center'});const r=n.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,disabled:!!n.disabled,width:r.width,height:r.height};})()")
                assert point["width"]>0 and point["height"]>0 and not point["disabled"],selector
                await call("Input.dispatchMouseEvent",{"type":"mouseMoved","x":point["x"],"y":point["y"]})
                await call("Input.dispatchMouseEvent",{"type":"mousePressed","x":point["x"],"y":point["y"],"button":"left","clickCount":1})
                await call("Input.dispatchMouseEvent",{"type":"mouseReleased","x":point["x"],"y":point["y"],"button":"left","clickCount":1})
            async def fill(selector,value):
                await js("(()=>{const n=document.querySelector("+json.dumps(selector)+");n.value="+json.dumps(value)+";n.dispatchEvent(new Event('input',{bubbles:true}));})()")
            async def until(expression):
                for _ in range(100):
                    if await js(expression): return
                    await asyncio.sleep(.1)
                (output/"failure.txt").write_text(str(await js("document.body.innerText"))+"\n"+json.dumps(errors),encoding="utf-8")
                shot=await call("Page.captureScreenshot",{"format":"png"})
                (output/"failure.png").write_bytes(base64.b64decode(shot["data"]))
                raise RuntimeError("UI condition timed out: "+expression+"; details in runtime/browser/failure.txt")
            await call("Runtime.enable")
            await call("Page.enable")
            await call("Network.enable")
            downloads=output/"downloads"
            downloads.mkdir(exist_ok=True)
            await call("Browser.setDownloadBehavior",{"behavior":"allow","downloadPath":str(downloads),"eventsEnabled":True})
            await call("Emulation.setDeviceMetricsOverride",{"width":1440,"height":1000,"deviceScaleFactor":1,"mobile":False})
            await call("Page.navigate",{"url":f"http://127.0.0.1:{port}"})
            await until("Boolean(document.querySelector('#access-token'))")
            token=(output/"test-token.txt").read_text(encoding="utf-8")
            api=httpx.Client(base_url=f"http://127.0.0.1:{port}",headers={"Authorization":"Bearer "+token},trust_env=False,timeout=20)
            def get(path):
                response=api.get(path)
                response.raise_for_status()
                return response.json()
            async def completed(previous=None):
                await until("location.hash.startsWith('#task=')"+(" && location.hash !== "+json.dumps(previous) if previous else ""))
                await until("document.querySelector('#task-overview').textContent.includes('执行完成')")
                await until("Boolean(document.querySelector('#download-docx'))")
                rid=(await js("location.hash")).split("=",1)[1]
                result=get("/api/tasks/"+rid)
                assert result["status"]=="completed",result["reason"]
                assert result["config"]["provider"].startswith("mock-")
                assert result["delivery"]["model_mode"]=="simulated"
                assert result["teacher_status"]=="not_reviewed" and result["check_status"]=="incomplete"
                verified_runs.append({"run_id":rid,"mode":result["task"]["mode"],"route":result["route"]["path"],
                    "calls":result["usage"]["model_calls"],"check_status":result["check_status"],"teacher_status":result["teacher_status"]})
                return result
            async def choose_question(intent):
                await click("#optimize-0")
                await until("!document.querySelector('#composer').hidden && !document.querySelector('#history-mode').hidden")
                assert original_version in await js("document.querySelector('#base-summary').textContent")
                await fill("#intent",intent)
                await click('.allowed-path[data-path="/blocks/0/question"]')
                assert await js("[...document.querySelectorAll('.allowed-path:checked')].map(n=>n.dataset.path)")==["/blocks/0/question"]
            await fill("#access-token",token)
            await click("#login-form button[type=submit]")
            await until("!document.querySelector('#workspace').hidden")
            checks.append("login via visible button")
            # Required field errors must appear before any task is created.
            count_before=len(get("/api/tasks")["tasks"])
            await click("#submit-task")
            await until("['subject','grade','topic'].every(id=>document.getElementById(id).getAttribute('aria-invalid')==='true' && document.getElementById(id+'-error').textContent.trim())")
            assert len(get("/api/tasks")["tasks"])==count_before
            await screenshot("field-errors.png")
            checks.append("empty required fields show associated errors and create no task")
            # Start a clean form through the UI after preserving the validation
            # screenshot, so the representative composer has no stale errors.
            await click("#new-task")
            topic="用证据解释蒸发现象（浏览器合成样例）"
            await fill("#subject","科学")
            await fill("#grade","五年级")
            await fill("#topic",topic)
            await js("scrollTo(0,0)")
            await screenshot("composer.png")
            await click("#submit-task")
            base=await completed()
            original_version=base["versions"][-1]["version_id"]
            checks.append("ordinary new task completes in background with simulated labels")
            run_hash=await js("location.hash")
            await call("Page.reload")
            await until("document.querySelector('#task-overview').textContent.includes('执行完成')")
            assert await js("location.hash")==run_hash
            body=await js("document.body.innerText")
            assert "模拟" in body and "尚未确认" in body and "检查未完成" in body
            assert not await js("document.documentElement.scrollWidth>innerWidth")
            await js("scrollTo(0,0)")
            await screenshot("result.png")
            checks.extend(["reload retains same task","independent simulated/check/teacher status","desktop no horizontal overflow"])
            # Click the UI download controls; inspect the actual local downloads,
            # not an alternate direct download endpoint used by the test.
            files={}
            for fmt in ("json","md","docx"):
                await click("#download-"+fmt)
                path=downloads/("lesson-"+base["run_id"]+"."+fmt)
                for _ in range(100):
                    if path.is_file() and path.stat().st_size>0 and not path.with_suffix(path.suffix+".crdownload").exists(): break
                    await asyncio.sleep(.1)
                else: raise AssertionError("UI download did not complete: "+fmt)
                raw=path.read_bytes()
                files[fmt]={"path":str(path.relative_to(output)),"bytes":len(raw),"sha256":hashlib.sha256(raw).hexdigest()}
                assert files[fmt]["sha256"]==next(entry["sha256"] for entry in base["exports"] if entry["format"]==fmt)
                if fmt=="json":
                    assert json.loads(raw)["version"]["version_id"]==original_version
                elif fmt=="md":
                    assert topic in raw.decode("utf-8") and original_version.replace("-", "\\-") in raw.decode("utf-8")
                else:
                    with zipfile.ZipFile(path) as archive:
                        assert "word/document.xml" in archive.namelist() and topic.encode() in archive.read("word/document.xml")
            checks.append("three visible download buttons produce nonempty JSON/Markdown/DOCX bound to the delivery")
            # Produce a newer child, then explicitly return to the older source
            # through the history list and fork that exact displayed version.
            await choose_question("补充明确观察对象与证据追问（浏览器测试）")
            await screenshot("history-scope.png")
            await click("#submit-task")
            child=await completed(run_hash)
            assert child["versions"][-1]["parent_version_id"]==original_version
            assert [op["path"] for op in child["versions"][-1]["changes"]]==["/blocks/0/question"]
            await click("#task-list .task-item:nth-of-type(2)")
            await until("location.hash === "+json.dumps(run_hash)+" && Boolean(document.querySelector('#optimize-0'))")
            await click("#view-0")
            assert original_version in await js("document.querySelector('#preview-panel').textContent")
            await choose_question("从明确旧稿增加另一个独立追问（浏览器测试）")
            await click("#submit-task")
            fork=await completed(run_hash)
            assert fork["versions"][-1]["parent_version_id"]==original_version!=child["versions"][-1]["version_id"]
            assert fork["task"]["base_version_id"]==original_version
            assert [op["path"] for op in fork["versions"][-1]["changes"]]==["/blocks/0/question"]
            assert get("/api/versions/"+original_version)==base["versions"][-1]
            await js("scrollTo(0,0)")
            await screenshot("history-result.png")
            checks.append("explicit older history version question-only fork preserves parent and original")
            # Upload only the DOCX created and downloaded above through the file
            # input. The subsequent API reads verify, but do not perform, actions.
            await click("#new-task")
            await click("#mode-upload")
            for field,value in (("subject","科学"),("grade","五年级"),("topic",topic)):
                await fill("#"+field,value)
            document=await call("DOM.getDocument",{})
            node=await call("DOM.querySelector",{"nodeId":document["root"]["nodeId"],"selector":"#docx-file"})
            await call("DOM.setFileInputFiles",{"nodeId":node["nodeId"],"files":[str(output/files["docx"]["path"])]})
            await until("document.querySelector('#upload-status').textContent.includes('已保存原件') && !document.querySelector('#submit-task').disabled")
            source_id=await js("document.querySelector('#base-summary').textContent.match(/source-[a-f0-9]{32}/)[0]")
            parsed=get("/api/uploads/"+source_id)
            assert parsed["sha256"]==files["docx"]["sha256"]
            if parsed.get("support"):
                await click("#upload-status details > summary")
                support_rows=await js("[...document.querySelectorAll('#upload-status details li')].map(n=>n.innerText.trim())")
                assert len(support_rows)==len(parsed["support"])
                assert all("：" in row and any("\u4e00"<=char<="\u9fff" for char in row) for row in support_rows)
                support_text="\n".join(support_rows)
                assert all(str(key) not in support_text and str(value) not in support_text for key,value in parsed["support"].items())
                assert any("普通段落：" in row and "支持提取" in row for row in support_rows)
                assert any("图片：" in row and "不提取" in row for row in support_rows)
            await js("document.querySelector('#upload-status').scrollIntoView({block:'start'})")
            await screenshot("upload-parsing.png")
            paragraph=next(index for index,block in enumerate(parsed["blocks"]) if block["kind"]=="paragraph" and block["text"].strip())
            path=f"/blocks/{paragraph}/text"
            assert path in parsed["locator_map"]
            assert "解析" in await js("document.querySelector('#upload-status').textContent")
            if paragraph:
                await click(f"#scope-list .scope-block:nth-child({paragraph+1}) > summary")
            await fill("#intent","为选中的原文段落追加需要教师核对的说明（浏览器合成测试）")
            await click(f'.allowed-path[data-path="{path}"]')
            assert await js("[...document.querySelectorAll('.allowed-path:checked')].map(n=>n.dataset.path)")==[path]
            assert parsed["blocks"][paragraph]["source_locator"] in await js("document.querySelector('#scope-list').textContent")
            await screenshot("upload-mapping.png")
            await click("#submit-task")
            imported=await completed("#new")
            assert imported["task"]["source_id"]==source_id
            assert imported["route"]["path"]=="local_patch"
            assert len(imported["versions"])==2
            normalized,modified=imported["versions"]
            assert modified["parent_version_id"]==normalized["version_id"]
            assert normalized["content"]["blocks"][paragraph]["text"]==parsed["blocks"][paragraph]["text"]
            assert [op["path"] for op in modified["changes"]]==[path]
            assert modified["changes"][0]["before"]==parsed["blocks"][paragraph]["text"]
            assert get("/api/uploads/"+source_id)==parsed
            await js("scrollTo(0,0)")
            await screenshot("upload-result.png")
            checks.append("DOCX file input upload displays parsing/support/location and optimizes one explicit paragraph without replacing original")
            # Exercise the third execution route through the same teacher form.
            await click("#new-task")
            for field,value in (("subject","数学"),("grade","六年级"),("topic","比例与证据（浏览器合成多课时）"),("session-minutes","40,35")):
                await fill("#"+field,value)
            await click("#submit-task")
            complex_run=await completed("#new")
            assert complex_run["route"]["path"]=="complex"
            blocks=complex_run["versions"][-1]["content"]["blueprint"]["activities"]
            assert [sum(b["minutes"] for b in blocks if b["session"]==session) for session in (1,2)]==[40,35]
            await js("scrollTo(0,0)")
            await screenshot("complex-result.png")
            checks.append("multisession form reaches complex route with exact per-session time totals")
            await call("Emulation.setDeviceMetricsOverride",{"width":390,"height":844,"deviceScaleFactor":1,"mobile":True})
            assert not await js("document.documentElement.scrollWidth>innerWidth"),"mobile overflow"
            await screenshot("mobile.png")
            checks.append("mobile no horizontal overflow")
            await click("#logout")
            assert await js("document.querySelector('#workspace').hidden && !sessionStorage.getItem('lesson-studio-token')")
            assert not errors,errors
            checks.append("logout clears token and private workspace")
            all_usage=[get("/api/tasks/"+run["run_id"])["usage"] for run in verified_runs]
            assert all(entry["actual"]==0 and entry["currency"] is None for usage in all_usage for entry in usage["entries"])
            nonlocal_page_requests=[host for host in page_requests if host not in {"127.0.0.1","localhost"}]
            assert not nonlocal_page_requests,nonlocal_page_requests
            checks.append("observed page HTTP traffic stays local and mock tasks have no billable usage")
            evidence={"status":"passed","browser":"isolated headless Chrome","created_at_utc":datetime.now(timezone.utc).isoformat(),
                "input_scope":"self-authored synthetic","teacher_review":"not_reviewed","model_mode":"simulated",
                "checks":checks,"screenshots":screenshots,"downloads":files,"runs":verified_runs,
                "history":{"original_version":original_version,"newer_child":child["versions"][-1]["version_id"],"explicit_old_fork":fork["versions"][-1]["version_id"]},
                "upload":{"source_id":source_id,"blocks":len(parsed["blocks"]),"locator_count":len(parsed["locator_map"]),"selected_path":path,"losses":parsed["losses"],"support_display":"Chinese labels and descriptions; raw API enums hidden"},
                "usage":{"model_calls":sum(u["model_calls"] for u in all_usage),"actual_cost":0,"provider_mode":"mock"},
                "network":{"observed_page_http_requests":len(page_requests),"nonlocal_page_http_requests":len(nonlocal_page_requests),"hosts":sorted(set(page_requests))},
                "console_errors":errors,"limitations":["Synthetic browser workflow evidence is not teacher acceptance or semantic quality validation.","DOCX ZIP/XML checks do not replace Word page rendering.","Network evidence covers the inspected page, not operating-system or browser background traffic."]}
            (output/"ui-evidence.json").write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding="utf-8")
            print("UI smoke passed; "+str(len(checks))+" actual UI checks, "+str(len(verified_runs))+" tasks; runtime/browser/ui-evidence.json")
    finally:
        if api:
            api.close()
        for child_process in (process,server):
            if child_process:
                child_process.terminate()
                try: child_process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child_process.kill()
                    child_process.wait(timeout=5)


if __name__=="__main__": asyncio.run(main())
