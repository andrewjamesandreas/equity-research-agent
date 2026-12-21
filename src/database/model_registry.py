"""Register every mapped table on ``Base.metadata`` by importing its model module.

Importing this module is the single way application startup, Alembic and tests
load the complete model graph before ``configure_mappers()`` or autogenerate
run. Add one import here for each new model module;
``tests/database/test_alembic_models_in_sync.py`` fails when a module under
``src/database/`` defines a table that this module does not register.
"""

from sqlalchemy.orm import configure_mappers

import database.accounts.models  # noqa: F401
import database.documents.assessment_evaluation_models  # noqa: F401
import database.documents.evaluation_models  # noqa: F401
import database.documents.memo_evaluations  # noqa: F401
import database.documents.models  # noqa: F401
import database.documents.parser_evaluations  # noqa: F401
import database.financial.acquisition_checks  # noqa: F401
import database.financial.acquisitions  # noqa: F401
import database.financial.analysis_sets  # noqa: F401
import database.financial.peer_sets  # noqa: F401
import database.financial.provider_payloads  # noqa: F401
import database.financial.standardized_facts  # noqa: F401
import database.financial.unavailability  # noqa: F401
import database.manifest.manifest  # noqa: F401
import database.question_assessment.models  # noqa: F401
import database.research_jobs.models  # noqa: F401
import database.research_memo.models  # noqa: F401

__all__ = ["configure_orm_mappings"]


def configure_orm_mappings() -> None:
    """Resolve all registered model relationships before database work begins."""
    configure_mappers()
