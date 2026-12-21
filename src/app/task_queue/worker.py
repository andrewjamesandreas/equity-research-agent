"""Define the task queue and available tasks"""

import logging
import uuid

from app.task_queue.broker import broker
from app.services.documents.sec_edgar.processing import run_sec_filing_processing_job
from app.services.research_jobs.pipeline import resume_saved_memo, run_full_pipeline
from app.config.logging import setup_logging

setup_logging()
logger = logging.getLogger(__name__)


@broker.task
async def readiness_probe() -> str:
    """Check queue dispatch and execution without providers or ResearchJobs."""
    return "ready"


@broker.task
async def run_analysis_task(research_job_id: uuid.UUID):
    """Run the financial memo workflow via the Taskiq queue."""
    await run_full_pipeline(research_job_id)


@broker.task
async def resume_memo_task(research_job_id: uuid.UUID, token: uuid.UUID) -> None:
    """Resume memo writing on the exact saved publications for this delivery."""
    await resume_saved_memo(research_job_id, token)


@broker.task
async def run_sec_filing_processing_task(job_id: uuid.UUID) -> None:
    """Process one durable SEC job; queue redelivery is safely ignored."""
    await run_sec_filing_processing_job(job_id)
