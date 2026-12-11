"""Rewrite an original sample through the web form and download its outputs."""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
STATUS_FIELDS = {"status", "progress", "message", "chunks_done", "chunks_total"}


def main() -> None:
    from app.main import app

    sample = ROOT / "samples" / "river-lantern.txt"
    with TemporaryDirectory(prefix="pingshu-smoke-") as workspace:
        os.environ["WORKSPACE_DIR"] = workspace
        with TestClient(app) as client:
            home = client.get("/")
            home.raise_for_status()
            assert "评书文字改写工具" in home.text
            assert client.get("/static/style.css").headers["content-type"].startswith("text/css")

            response = client.post(
                "/jobs",
                data={"pingshu_mode": "rule"},
                files={"book": (sample.name, sample.read_bytes(), "text/plain")},
                follow_redirects=False,
            )
            assert response.status_code == 303, response.text
            job_url = response.headers["location"]
            job = client.get(f"/api{job_url}")
            job.raise_for_status()
            assert job.json().keys() == STATUS_FIELDS
            assert job.json()["status"] == "done", job.json()["message"]
            assert client.get(job_url).is_success

            for name in ("pingshu_script.md", "pingshu_marked.txt", "voxcpm2_script.txt"):
                output = client.get(f"{job_url}/download/{name}")
                output.raise_for_status()
                assert "小满" in output.content.decode("utf-8")
            assert client.get(f"{job_url}/download/missing.txt").status_code == 404

            invalid = client.post(
                "/jobs",
                files={"book": ("broken.pdf", b"not a PDF", "application/pdf")},
                follow_redirects=False,
            )
            assert invalid.status_code == 303, invalid.text
            invalid_url = invalid.headers["location"]
            error = client.get(f"/api{invalid_url}").json()
            assert error.keys() == STATUS_FIELDS and error["status"] == "error"
            assert error["message"] == "改写未完成。错误详情保存在本机的任务记录中。"
            assert error["message"] in client.get(invalid_url).text
    print("OK – sample upload, local rewrite, job page, and three downloads")


if __name__ == "__main__":
    main()
