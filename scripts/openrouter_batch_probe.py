#!/usr/bin/env python3
"""Submit minimal OpenRouter batch jobs and read them back.

Non-production acceptance helper for ``adapters/openrouter_batch.py``.  It
submits one tiny chat request per model, prints the Batch ID, then polls the
provider until the job reaches a terminal state and prints the per-item result
and the reasoning tier that was actually sent.

Credentials come from the environment (``OPENROUTER_API_KEY``); nothing is
written to the repository.  Each run uses its own job store when ``--store`` is
given, so re-running the same content does not resubmit it.

Usage::

    set OPENROUTER_API_KEY=...            # Windows
    python scripts/openrouter_batch_probe.py --store state/openrouter_batches_probe

Exit code 0 means every model produced a final result without item errors.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from adapters.openrouter_batch import (  # noqa: E402
    BATCH_MODELS,
    BatchError,
    BatchRequestRejected,
    BatchSubmissionUnconfirmed,
    BatchJobStore,
    OpenRouterBatchClient,
    OpenRouterBatchService,
    resolve_batch_spec,
)

DEFAULT_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"


async def _run_one(
    service: OpenRouterBatchService,
    model: str,
    effort: str | None,
    prompt: str,
    poll_seconds: float,
    timeout_seconds: float,
) -> bool:
    spec = resolve_batch_spec(model)
    messages = [{"role": "user", "content": prompt}]
    try:
        job = await service.submit(messages, model=model, reasoning_effort=effort)
    except BatchSubmissionUnconfirmed as error:
        print(f"[{spec.base_model_id}] {error}")
        return False
    except BatchError as error:
        print(f"[{spec.base_model_id}] submit failed: {error}")
        return False

    print(
        json.dumps(
            {
                "model": spec.base_model_id,
                "batch_variant": spec.batch_model_id,
                "job_id": job.job_id,
                "batch_id": job.batch_id,
                "state": job.state,
                "reasoning_effort": job.reasoning_effort,
                "idempotency_key": job.idempotency_key,
            },
            ensure_ascii=False,
        )
    )
    if not job.batch_id:
        return False

    waited = 0.0
    while not job.is_terminal and waited < timeout_seconds:
        await asyncio.sleep(poll_seconds)
        waited += poll_seconds
        try:
            job = await service.refresh(job.job_id)
        except BatchRequestRejected as error:
            print(f"[{spec.base_model_id}] status rejected: {error}")
            return False
        except BatchError as error:
            print(f"[{spec.base_model_id}] status deferred: {error}")
            continue
        print(
            json.dumps(
                {
                    "model": spec.base_model_id,
                    "state": job.state,
                    "provider_status": job.provider_status,
                    "elapsed_s": round(waited, 1),
                },
                ensure_ascii=False,
            )
        )

    print(
        json.dumps(
            {
                "model": spec.base_model_id,
                "final_state": job.state,
                "result_counts": job.result_counts,
                "results": job.results,
                "error": job.error,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return job.state == "completed" and not (job.result_counts or {}).get("failed")


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        help="base or :batch model id; repeatable (default: every catalogue entry)",
    )
    parser.add_argument("--effort", default=None, help="reasoning tier override")
    parser.add_argument("--prompt", default="Reply with the single word: ok")
    parser.add_argument("--store", default=None, help="job store directory")
    parser.add_argument("--poll-seconds", type=float, default=15.0)
    parser.add_argument("--timeout-seconds", type=float, default=900.0)
    args = parser.parse_args()

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        print("OPENROUTER_API_KEY is not set; nothing was submitted.")
        return 2

    chat_url = os.environ.get("OPENROUTER_CHAT_URL", DEFAULT_CHAT_URL)
    store_root = Path(args.store) if args.store else REPO_ROOT / "state" / "openrouter_batches_probe"
    client = OpenRouterBatchClient(api_key=api_key, chat_completions_url=chat_url)
    service = OpenRouterBatchService(client, BatchJobStore(store_root))
    models = args.model or list(BATCH_MODELS)

    ok = True
    try:
        for model in models:
            ok = await _run_one(
                service,
                model,
                args.effort,
                args.prompt,
                args.poll_seconds,
                args.timeout_seconds,
            ) and ok
    finally:
        await service.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
# HASHI-Fingerprint: hfp_6d1702490da944058259e50a749162b1
