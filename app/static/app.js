const jobId = document.body.dataset.jobId;

async function refreshJob() {
  if (!jobId) return;
  const response = await fetch(`/api/jobs/${jobId}`, { cache: "no-store" });
  if (!response.ok) return;
  const job = await response.json();
  document.querySelector("#status").textContent = job.status;
  document.querySelector("#progress-label").textContent = `${job.progress}%`;
  document.querySelector("#progress-bar").style.width = `${job.progress}%`;
  document.querySelector("#message").textContent = job.message;
  document.querySelector("#chunks").textContent = `${job.chunks_done}/${job.chunks_total}`;
  if (job.status === "done" || job.status === "error") {
    window.location.reload();
  }
}

setInterval(refreshJob, 2000);
