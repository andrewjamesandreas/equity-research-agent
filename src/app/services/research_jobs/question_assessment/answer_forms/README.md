# Answer forms

Each file is the committed JSON schema of one registered answer-form version.
The model receives this schema unchanged for every batch that pins the version.
`ANSWER_FORMS` in [citations.py](../citations.py) maps each version to its file
and parser.

Don't edit a file after its version is registered, because saved batches compare
their schema with it. Add a new file and version instead. The
[question assessment guide](../README.md#answer-forms) explains how batches use
these forms.
