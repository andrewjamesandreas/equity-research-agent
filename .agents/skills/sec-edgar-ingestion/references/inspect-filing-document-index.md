# Inspect a filing's document index

Read when the caller's policy includes documents beyond `primaryDocument`.

Given a CIK and accession number:

1. Fetch the filing archive's document index using the shared SEC HTTP client.
2. List every document in the accession, retaining its filename, SEC document
   type, description, sequence, and archive URL.
3. Identify the primary document from filing metadata and verify it appears in
   the index.
4. Apply caller-supplied document rules to the primary document and exhibits.
5. Persist every selected primary document or exhibit as a separate document
   record under the same accession.

Do not infer exhibit filenames from convention or relevance from content. The
index is the authoritative document set for the accession. An unselected
exhibit remains discoverable in manifest index metadata.
