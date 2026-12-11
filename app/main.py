from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Annotated

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app.book_import import SUPPORTED_EXTENSIONS, extract_text
from app.config import ROOT_DIR, get_settings
from app.jobs import job_dir, list_jobs, load_job, save_job, update_job, utc_now
from app.pingshu import PingshuOptions, PingshuSegment, normalize_mode, rewrite_chunk_to_pingshu, segments_to_markdown
from app.text_processing import chunk_chapters, clean_text, split_chapters


app = FastAPI(title="Pingshu Text Adapter")
templates = Jinja2Templates(directory=str(ROOT_DIR / "app" / "templates"))
app.mount("/static", StaticFiles(directory=str(ROOT_DIR / "app" / "static")), name="static")


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    settings = get_settings()
    local_llm = _resolve_llm_config(settings, "local_ollama")
    cloud_llm = _resolve_llm_config(settings, "cloud_qwen_plus")
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "jobs": list_jobs(settings.workspace_path)[:10],
            "supported": ", ".join(sorted(SUPPORTED_EXTENSIONS)),
            "default_max_chars": settings.default_max_chars,
            "local_llm_ready": all(local_llm.values()),
            "cloud_llm_ready": all(cloud_llm.values()),
        },
    )


@app.post("/jobs")
async def create_job(
    background_tasks: BackgroundTasks,
    title: Annotated[str, Form()] = "",
    pingshu_mode: Annotated[str, Form()] = "rule",
    llm_backend: Annotated[str, Form()] = "local_ollama",
    pingshu_audience: Annotated[str, Form()] = "亲子启蒙",
    pingshu_duration_minutes: Annotated[int, Form()] = 8,
    pingshu_language_style: Annotated[str, Form()] = "现代口语评书",
    max_chars: Annotated[int, Form()] = 1800,
    pasted_text: Annotated[str, Form()] = "",
    book: UploadFile | None = File(default=None),
) -> RedirectResponse:
    settings = get_settings()
    job_id = uuid.uuid4().hex[:12]
    root = job_dir(settings.workspace_path, job_id)
    uploads = root / "uploads"
    output = root / "output"
    uploads.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)

    source_kind = "text"
    source_path = uploads / "pasted_text.txt"
    safe_book_name = ""
    if book and book.filename:
        ext = Path(book.filename).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Unsupported book type: {ext}")
        safe_book_name = _safe_filename(book.filename)
        source_path = uploads / safe_book_name
        await _save_upload(book, source_path)
        source_kind = "file"
    elif pasted_text.strip():
        source_path.write_text(pasted_text.strip(), encoding="utf-8")
    else:
        raise HTTPException(status_code=400, detail="请上传文件，或者粘贴一段文字。")

    mode = normalize_mode(pingshu_mode)
    if mode == "none":
        mode = "rule"

    job = {
        "id": job_id,
        "title": title.strip() or Path(safe_book_name).stem or "评书改写稿",
        "status": "queued",
        "message": "等待后台任务开始",
        "progress": 0,
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "source_kind": source_kind,
        "source_path": str(source_path),
        "pingshu_mode": mode,
        "llm_backend": llm_backend if llm_backend in {"local_ollama", "cloud_qwen_plus"} else "local_ollama",
        "pingshu_audience": pingshu_audience.strip() or "亲子启蒙",
        "pingshu_duration_minutes": max(3, min(int(pingshu_duration_minutes or 8), 60)),
        "pingshu_language_style": pingshu_language_style.strip() or "现代口语评书",
        "max_chars": max(600, min(int(max_chars or settings.default_max_chars), 4000)),
        "chunks_total": 0,
        "chunks_done": 0,
        "outputs": {},
    }
    save_job(settings.workspace_path, job)
    background_tasks.add_task(process_job, job_id)
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, job_id: str) -> HTMLResponse:
    job = _load_or_404(job_id)
    job["message"] = _job_message(job)
    return templates.TemplateResponse(request=request, name="job.html", context={"job": job})


@app.get("/api/jobs/{job_id}")
def job_status(job_id: str) -> dict:
    job = _load_or_404(job_id)
    return {
        "status": job["status"],
        "progress": job.get("progress", 0),
        "message": _job_message(job),
        "chunks_done": job.get("chunks_done", 0),
        "chunks_total": job.get("chunks_total", 0),
    }


@app.post("/jobs/{job_id}/resume")
def resume_job(background_tasks: BackgroundTasks, job_id: str) -> RedirectResponse:
    settings = get_settings()
    job = _load_or_404(job_id)
    if job.get("status") not in {"error", "done"}:
        raise HTTPException(status_code=409, detail="任务还在运行中，不能重复续写。")
    update_job(
        settings.workspace_path,
        job_id,
        status="queued",
        message="已加入续写队列，将跳过已保存的段落",
        progress=min(int(job.get("progress") or 0), 95),
    )
    background_tasks.add_task(process_job, job_id, True)
    return RedirectResponse(url=f"/jobs/{job_id}", status_code=303)


@app.get("/jobs/{job_id}/download/{name}")
def download(job_id: str, name: str) -> FileResponse:
    settings = get_settings()
    _load_or_404(job_id)
    output = (job_dir(settings.workspace_path, job_id) / "output").resolve()
    path = (output / name).resolve()
    if path.parent != output or not path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path, filename=name)


def process_job(job_id: str, resume: bool = False) -> None:
    settings = get_settings()
    try:
        update_job(
            settings.workspace_path,
            job_id,
            status="extracting",
            message="正在读取已保存内容" if resume else "正在提取文字",
            progress=5,
        )
        job = load_job(settings.workspace_path, job_id)
        root = job_dir(settings.workspace_path, job_id)
        output = root / "output"
        output.mkdir(parents=True, exist_ok=True)
        source_path = Path(job["source_path"])

        raw_text = source_path.read_text(encoding="utf-8") if job.get("source_kind") == "text" else extract_text(source_path)
        text = clean_text(raw_text)
        if not text:
            raise RuntimeError("没有提取到可改写文字。扫描 PDF 请先 OCR。")
        (output / "clean_text.txt").write_text(text, encoding="utf-8")

        chapters = split_chapters(text)
        chunks = chunk_chapters(chapters, int(job.get("max_chars") or settings.default_max_chars))
        if not chunks:
            raise RuntimeError("没有生成可改写分段。")
        (output / "source_chunks.json").write_text(
            json.dumps([chunk.to_dict() for chunk in chunks], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        update_job(
            settings.workspace_path,
            job_id,
            status="adapting",
            message=f"已拆成 {len(chunks)} 段，正在{'续写' if resume else '改写'}评书稿",
            progress=15,
            chunks_total=len(chunks),
            chunks_done=0,
            chapters=[{"title": chapter.title, "chars": len(chapter.text)} for chapter in chapters],
        )

        llm_backend = job.get("llm_backend", "local_ollama")
        llm_config = _resolve_llm_config(settings, llm_backend)
        if job.get("pingshu_mode", "rule") == "llm" and not all(llm_config.values()):
            raise RuntimeError("当前 LLM 后端缺少配置。请根据 .env.example 配置服务地址、模型和所需的 API Key。")
        options = PingshuOptions(
            mode=job.get("pingshu_mode", "rule"),
            audience=job.get("pingshu_audience", "亲子启蒙"),
            duration_minutes=int(job.get("pingshu_duration_minutes") or 8),
            language_style=job.get("pingshu_language_style", "现代口语评书"),
            llm_base_url=llm_config["base_url"],
            llm_api_key=llm_config["api_key"],
            llm_model=llm_config["model"],
            llm_timeout=settings.pingshu_llm_timeout,
        )

        segments_path = output / "pingshu_segments.json"
        segments = _load_saved_segments(segments_path)
        completed = _valid_completed_segments(segments, chunks, options)
        if completed:
            segments = [completed[index] for index in sorted(completed)]
            _write_pingshu_outputs(output, segments, options)
            update_job(
                settings.workspace_path,
                job_id,
                message=f"已找到 {len(completed)}/{len(chunks)} 段缓存，继续后面的段落",
                chunks_done=len(completed),
                progress=15 + int(len(completed) / max(len(chunks), 1) * 75),
                outputs=_output_manifest(),
            )

        for index, chunk in enumerate(chunks, start=1):
            saved = completed.get(index)
            if saved:
                continue
            update_job(
                settings.workspace_path,
                job_id,
                status="adapting",
                message=f"正在{'续写' if resume else '改写'}第 {index}/{len(chunks)} 段为评书稿",
                progress=15 + int((index - 1) / max(len(chunks), 1) * 75),
                chunks_done=index - 1,
                chunks_total=len(chunks),
                outputs=_output_manifest() if segments else {},
            )
            segment = rewrite_chunk_to_pingshu(chunk, options, index, len(chunks))
            completed[index] = segment
            segments = [completed[item] for item in sorted(completed)]
            _write_pingshu_outputs(output, segments, options)
            update_job(
                settings.workspace_path,
                job_id,
                message=f"已保存第 {index}/{len(chunks)} 段，可中断后续写",
                progress=15 + int(index / max(len(chunks), 1) * 75),
                chunks_done=len(completed),
                chunks_total=len(chunks),
                outputs=_output_manifest(),
            )

        update_job(
            settings.workspace_path,
            job_id,
            status="done",
            message="评书稿已生成",
            progress=100,
            chunks_done=len(chunks),
            outputs=_output_manifest(),
        )
    except Exception as exc:
        try:
            job = load_job(settings.workspace_path, job_id)
            chunks_done = int(job.get("chunks_done") or 0)
            chunks_total = int(job.get("chunks_total") or 0)
            detail = str(exc)
            if chunks_done and chunks_done < chunks_total:
                detail = f"{detail}\n\n已保存 {chunks_done}/{chunks_total} 段。续费或恢复额度后，点击“继续改写”会从下一段开始。"
            update_job(settings.workspace_path, job_id, status="error", message=detail, outputs=_output_manifest())
        except Exception:
            update_job(settings.workspace_path, job_id, status="error", message=str(exc))


async def _save_upload(upload: UploadFile, destination: Path) -> None:
    with destination.open("wb") as out:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)


def _safe_filename(name: str) -> str:
    name = name.strip().replace("\\", "_").replace("/", "_")
    name = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._ -]+", "_", name)
    return name[:120].strip(" ._") or "file"


def _plain_script(markdown: str) -> str:
    lines: list[str] = []
    for line in markdown.splitlines():
        if line.startswith("#") or line.startswith("- "):
            continue
        if line.startswith("说明："):
            continue
        if line.strip():
            lines.append(line)
    return "\n".join(lines).strip() + "\n"


def _voxcpm2_script(marked_text: str) -> str:
    style = "narration"
    blocks: list[str] = []
    current: list[str] = []

    def flush() -> None:
        nonlocal current
        text = _clean_voxcpm2_text("\n".join(current))
        current = []
        if not text:
            return
        blocks.append(f"({_voxcpm2_control(style)}){text}")

    for raw_line in marked_text.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line in {"[慢]", "[快]", "[低声]"}:
            flush()
            style = {"[慢]": "slow", "[快]": "fast", "[低声]": "low"}[line]
            continue
        if line == "[停顿]":
            flush()
            blocks.append("……")
            style = "narration"
            continue
        current.append(line)
    flush()
    return "\n\n".join(blocks).strip() + "\n"


def _clean_voxcpm2_text(text: str) -> str:
    text = re.sub(r"\[(?:慢|快|低声|停顿)\]", "", text)
    text = re.sub(r"\[[^\]\r\n]{1,16}\]", "", text)
    text = text.replace(" / ", "，").replace("/", "，")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n+", "\n", text)
    return text.strip()


def _voxcpm2_control(style: str) -> str:
    base = "中文评书式有声书，说书人聊天腔，像把故事讲给孩子听；短句有收口，关键字稍重，人物声音只轻微区分，不模仿名家嗓音、沙哑声或鼻音"
    controls = {
        "narration": f"{base}；语速中等，节奏稳，停顿清楚，说书人点评要自然",
        "slow": f"{base}；语速放慢，悬念感更强，重要画面和转折前停顿明显，句尾留一点余味",
        "fast": f"{base}；语速稍快，动作感强，节奏干净利落，但咬字清楚，不要喊叫",
        "low": f"{base}；声音压低一点，紧张、秘密、神秘感更强，语速稍慢，停顿明显",
    }
    return controls.get(style, controls["narration"])


def _load_saved_segments(path: Path) -> list[PingshuSegment]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    segments: list[PingshuSegment] = []
    for item in payload:
        try:
            segments.append(
                PingshuSegment(
                    index=int(item["index"]),
                    chapter_title=str(item["chapter_title"]),
                    source_chars=int(item["source_chars"]),
                    script=str(item["script"]),
                    method=str(item["method"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return segments


def _valid_completed_segments(
    segments: list[PingshuSegment],
    chunks: list,
    options: PingshuOptions,
) -> dict[int, PingshuSegment]:
    mode = normalize_mode(options.mode)
    completed: dict[int, PingshuSegment] = {}
    for segment in segments:
        if segment.index < 1 or segment.index > len(chunks):
            continue
        chunk = chunks[segment.index - 1]
        if segment.source_chars != len(chunk.text):
            continue
        if segment.method != mode:
            continue
        if not segment.script.strip():
            continue
        completed[segment.index] = segment
    return completed


def _write_pingshu_outputs(output: Path, segments: list[PingshuSegment], options: PingshuOptions) -> None:
    pingshu_text = segments_to_markdown(segments, options)
    marked_text = _plain_script(pingshu_text)
    voxcpm2_text = _voxcpm2_script(marked_text)
    (output / "pingshu_script.md").write_text(pingshu_text, encoding="utf-8")
    (output / "pingshu_segments.json").write_text(
        json.dumps([segment.to_dict() for segment in segments], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (output / "pingshu_plain.txt").write_text(voxcpm2_text, encoding="utf-8")
    (output / "voxcpm2_script.txt").write_text(voxcpm2_text, encoding="utf-8")
    (output / "pingshu_marked.txt").write_text(marked_text, encoding="utf-8")


def _output_manifest() -> dict[str, str]:
    return {
        "voxcpm2_script.txt": "VoxCPM2 导演稿",
        "pingshu_plain.txt": "VoxCPM2 口播稿",
        "pingshu_marked.txt": "通用标记稿",
        "pingshu_script.md": "完整评书稿",
        "pingshu_segments.json": "评书分段数据",
        "clean_text.txt": "清理后的原文",
        "source_chunks.json": "原文分段数据",
    }


def _load_or_404(job_id: str) -> dict:
    settings = get_settings()
    try:
        return load_job(settings.workspace_path, job_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Job not found") from exc


def _job_message(job: dict) -> str:
    if job["status"] == "error":
        return "改写未完成。错误详情保存在本机的任务记录中。"
    return str(job.get("message") or "")


def _resolve_llm_config(settings, backend: str) -> dict[str, str]:
    if backend == "cloud_qwen_plus":
        return {
            "api_key": settings.pingshu_cloud_llm_api_key or settings.pingshu_llm_api_key,
            "base_url": settings.pingshu_cloud_llm_base_url or settings.pingshu_llm_base_url,
            "model": settings.pingshu_cloud_llm_model or settings.pingshu_llm_model,
        }
    if backend == "local_ollama":
        return {
            "api_key": settings.pingshu_local_llm_api_key or "ollama",
            "base_url": settings.pingshu_local_llm_base_url or "http://127.0.0.1:11434/v1",
            "model": settings.pingshu_local_llm_model,
        }
    return {
        "api_key": settings.pingshu_llm_api_key,
        "base_url": settings.pingshu_llm_base_url,
        "model": settings.pingshu_llm_model,
    }
