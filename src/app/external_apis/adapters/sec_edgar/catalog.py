"""Authoritative SEC Edgar endpoint and interpretation vocabulary."""

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class FilingPayload(BaseModel):
    """Filing payloads with metadata"""

    model_config = ConfigDict(populate_by_name=True)

    accession_number: str = Field(
        validation_alias=AliasChoices("accessionNumber", "accession_number")
    )
    filing_date: str = Field(validation_alias=AliasChoices("filingDate", "filing_date"))
    report_date: str = Field(validation_alias=AliasChoices("reportDate", "report_date"))
    acceptance_date_time: str = Field(
        validation_alias=AliasChoices("acceptanceDateTime", "acceptance_date_time")
    )
    act: str
    form: str
    file_number: str = Field(validation_alias=AliasChoices("fileNumber", "file_number"))
    film_number: str = Field(validation_alias=AliasChoices("filmNumber", "film_number"))
    core_type: str
    primary_document: str = Field(
        validation_alias=AliasChoices("primaryDocument", "primary_document")
    )
    primary_document_description: str = Field(
        validation_alias=AliasChoices(
            "primaryDocDescription",
            "primary_document_description",
        )
    )
    items: str
    is_xbrl: int = Field(ge=0, le=1, validation_alias=AliasChoices("isXBRL", "is_xbrl"))
    is_in_line_xbrl: int = Field(
        ge=0, le=1, validation_alias=AliasChoices("isInlineXBRL", "is_in_line_xbrl")
    )
