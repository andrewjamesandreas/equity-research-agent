"""Check a saved run's records and name what replay or resume still needs."""

from evaluation.sec_extraction import replay
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation
from evaluation.sec_extraction.frozen_run import (
    FrozenRunError,
    Purpose,
    open_frozen_run,
)


def check_saved_run(saved: SavedAssessmentEvaluation) -> dict:
    """Check stored identities and identify missing replay/resume prerequisites.

    Returns:
        The run's corrupt records as ``issues``, each operation's missing
        prerequisites, and whether the run is valid and ready for each.
    """
    issues = list(_problems(saved, "check").corrupt)
    replay_missing = _replay_missing(saved)
    resume_missing = list(_problems(saved, "resume").missing)
    return {
        "run_id": str(saved.run.id),
        "valid": not issues,
        "replay_ready": not issues and not replay_missing,
        "resume_ready": not issues and not resume_missing,
        "issues": issues,
        "replay_missing_prerequisites": replay_missing,
        "resume_missing_prerequisites": resume_missing,
        "missing_prerequisites": list(
            dict.fromkeys((*replay_missing, *resume_missing))
        ),
    }


def _problems(saved: SavedAssessmentEvaluation, purpose: Purpose) -> FrozenRunError:
    try:
        open_frozen_run(saved, purpose=purpose)
    except FrozenRunError as error:
        return error
    return FrozenRunError()


def _replay_missing(saved: SavedAssessmentEvaluation) -> list[str]:
    # Replay itself decides its prerequisites, so this check and the replay
    # command agree on reservation rows and failed responses.
    try:
        replay.replay_saved_responses(saved)
    except FrozenRunError as error:
        return list(error.missing)
    except (ValueError, TypeError, KeyError) as error:
        return [str(error)]
    return []
