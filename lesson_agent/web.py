"""Local teacher workspace and authenticated HTTP API. No public deployment default."""
from __future__ import annotations
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.exceptions import RequestValidationError
from pydantic import Field
from .product_contracts import V2,TaskSpec,ProductConfig,Conditions,Protection
from .product_service import ProductService
from .document_io import DEFAULT_LIMITS


class CreateBody(V2):
    task: TaskSpec
    config: ProductConfig = ProductConfig()
    idempotency_key: str = Field(min_length=1,max_length=200)


class ResumeBody(V2):
    conditions: Conditions
    allowed_paths: tuple[str,...] | None = None
    protections: tuple[Protection,...] | None = None
    design_change_authorized: bool | None = None


def create_app(service: ProductService | None=None, *, start_worker=True):
    service=service or ProductService()
    @asynccontextmanager
    async def lifespan(app):
        stop=asyncio.Event()
        worker=asyncio.create_task(service.worker(stop)) if start_worker else None
        yield
        stop.set()
        if worker:
            await worker
    app=FastAPI(title="教案工作台",version="2.0",lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    app.state.service=service

    @app.middleware("http")
    async def headers(request,call_next):
        if request.method not in {"GET","HEAD","OPTIONS"}:
            origin=request.headers.get("origin")
            if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
                return JSONResponse({"detail":"来源不匹配"},status_code=403)
        response=await call_next(request)
        response.headers.update({"X-Content-Type-Options":"nosniff","Referrer-Policy":"no-referrer","Cache-Control":"no-store",
            "Content-Security-Policy":"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    @app.exception_handler(KeyError)
    async def missing(request,exc):
        return JSONResponse({"detail":"资源不存在或无权访问"},status_code=404)

    @app.exception_handler(ValueError)
    async def invalid(request,exc):
        return JSONResponse({"detail":str(exc)[:500]},status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation(request,exc):
        # Never echo the entire request body in validation errors.
        return JSONResponse({"detail":[{"loc":list(e["loc"]),"msg":e["msg"],"type":e["type"]} for e in exc.errors()]},status_code=422)

    def owner(request:Request):
        value=request.headers.get("authorization","")
        if not value.startswith("Bearer "):
            raise HTTPException(401,"需要受控试用访问令牌")
        identity=service.store.authenticate(value[7:])
        if not identity:
            raise HTTPException(401,"访问令牌无效")
        return identity

    @app.get("/api/meta")
    def meta(identity=Depends(owner)):
        return {"providers":[{"id":k,"mode":v.mode} for k,v in service.providers.items()],"profiles":list(service.registry.profiles.values()),"upload_limits":DEFAULT_LIMITS,
                "notices":["默认离线模拟，不能代替真实语义评审或教师判断。","支持普通 DOCX 段落与简单表格；图片、公式、修订等会显示损失。","资料仅存本地；真实模型调用须受已配置供应商、资料范围与预算约束。","默认主动删除前保留；既有备份中的副本需单独删除。"]}

    @app.get("/api/tasks")
    def tasks(identity=Depends(owner)):
        return {"tasks":[{k:r[k] for k in ("run_id","status","stage","check_status","teacher_status","task","created_at","reason")} for r in service.store.list_tasks(identity)]}

    @app.post("/api/tasks",status_code=201)
    def create(body:CreateBody,identity=Depends(owner)):
        return {"run_id":service.create(identity,body.task,body.config,body.idempotency_key)}

    @app.get("/api/tasks/{run_id}")
    def read(run_id:str,identity=Depends(owner)):
        return service.summary(run_id,identity)

    @app.post("/api/tasks/{run_id}/cancel")
    def cancel(run_id:str,identity=Depends(owner)):
        service.store.cancel(run_id,identity)
        return {"status":service.store.read(run_id,identity)["status"]}

    @app.post("/api/tasks/{run_id}/resume")
    def resume(run_id:str,body:ResumeBody,identity=Depends(owner)):
        updates=body.model_dump(exclude_none=True,exclude={"schema_version","conditions"})
        service.resume(run_id,identity,body.conditions.model_dump(mode="json"),**updates)
        return {"run_id":run_id,"status":"queued"}

    @app.post("/api/tasks/{run_id}/confirm")
    def confirm(run_id:str,identity=Depends(owner)):
        service.store.confirm(run_id,identity)
        return {"teacher_status":"confirmed"}

    @app.delete("/api/tasks/{run_id}")
    def delete(run_id:str,identity=Depends(owner)):
        service.store.delete(run_id,identity)
        return {"deleted":True}

    @app.get("/api/versions/{version_id}")
    def version(version_id:str,identity=Depends(owner)):
        return service.store.version(version_id,identity)

    @app.post("/api/uploads",status_code=201)
    async def upload(request:Request,identity=Depends(owner)):
        data=bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data)>DEFAULT_LIMITS["max_bytes"]:
                raise HTTPException(413,"上传文件超过10MB限制")
        filename=unquote(request.headers.get("X-Filename","upload.docx"))
        if len(filename)>255 or any(x in filename for x in ("/","\\","\x00")):
            raise HTTPException(400,"文件名无效")
        return await asyncio.to_thread(service.upload,identity,bytes(data),filename)

    @app.get("/api/uploads/{source_id}")
    def original(source_id:str,identity=Depends(owner)):
        return service.store.upload(source_id,identity)

    @app.get("/api/uploads/{source_id}/original")
    def original_download(source_id:str,identity=Depends(owner)):
        service.store.upload(source_id,identity)
        with service.store.connect() as db:
            data=db.execute("SELECT original FROM p_uploads WHERE source_id=? AND owner=?",(source_id,identity)).fetchone()[0]
        return Response(data,media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",headers={"Content-Disposition":"attachment; filename=original.docx"})

    @app.delete("/api/uploads/{source_id}")
    def delete_upload(source_id:str,identity=Depends(owner)):
        service.store.upload(source_id,identity)
        if any(r["task"].get("source_id")==source_id for r in service.store.list_tasks(identity)):
            raise HTTPException(409,"原件仍被任务使用，请先删除相关任务")
        with service.store.connect() as db:
            db.execute("DELETE FROM p_uploads WHERE source_id=? AND owner=?",(source_id,identity))
        return {"deleted":True}

    @app.post("/api/tasks/{run_id}/exports/{format}")
    async def export(run_id:str,format:str,identity=Depends(owner)):
        service.store.read(run_id,identity)
        await asyncio.to_thread(service.export,run_id,(format,))
        return {"exports":service.store.exports(run_id)}

    @app.get("/api/tasks/{run_id}/exports/{format}")
    def download(run_id:str,format:str,identity=Depends(owner)):
        types={"json":"application/json","md":"text/markdown; charset=utf-8","docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
        if format not in types:
            raise HTTPException(404,"格式不存在")
        data=service.store.download(run_id,identity,format)
        return Response(data,media_type=types[format],headers={"Content-Disposition":f'attachment; filename="lesson.{format}"'})

    static=Path(__file__).parent/"static"
    @app.get("/")
    def index():
        return FileResponse(static/"index.html")
    @app.get("/{asset}")
    def assets(asset:str):
        if asset not in {"app.js","style.css"}:
            raise HTTPException(404)
        return FileResponse(static/asset)
    return app
