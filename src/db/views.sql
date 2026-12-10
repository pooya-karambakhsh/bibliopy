DROP VIEW IF EXISTS analysis_documents;
CREATE VIEW analysis_documents AS
SELECT
    d.id,
    d.ut,
    d.title,
    s.name AS source_name,
    d.doc_type,
    d.doc_type_raw,
    d.year,
    d.year_source,
    d.is_early_access,
    d.early_access_year,
    d.is_book_chapter,
    d.is_proceedings_paper,
    d.is_retracted,
    d.doi,
    d.language,
    d.times_cited,
    d.times_cited_all_db,
    d.export_date,
    COUNT(a.id) AS total_authors,
    CASE WHEN COUNT(a.id) = 1 THEN 1 ELSE 0 END AS is_sole_authored,
    CASE WHEN COUNT(a.id) > 1 THEN 1 ELSE 0 END AS is_co_authored
FROM Document d
LEFT JOIN Source s ON d.source_id = s.id
LEFT JOIN Authorship a ON d.id = a.document_id
GROUP BY d.id;

DROP VIEW IF EXISTS analysis_authorships;
CREATE VIEW analysis_authorships AS
SELECT
    a.id AS authorship_id,
    d.id AS document_id,
    d.ut,
    d.year,
    d.is_early_access,
    d.early_access_year,
    au.id AS author_id,
    au.name_key,
    au.display_name,
    a.author_seq,
    a.raw_author_string,
    a.orcid,
    a.match_method
FROM Authorship a
JOIN Document d ON a.document_id = d.id
JOIN Author au ON a.author_id = au.id;

DROP VIEW IF EXISTS analysis_document_keywords;
CREATE VIEW analysis_document_keywords AS
SELECT
    dk.id AS document_keyword_id,
    d.id AS document_id,
    d.ut,
    d.year,
    d.is_early_access,
    d.early_access_year,
    k.id AS keyword_id,
    k.keyword_norm,
    dk.keyword_raw,
    dk.keyword_type
FROM DocumentKeyword dk
JOIN Document d ON dk.document_id = d.id
JOIN Keyword k ON dk.keyword_id = k.id;

DROP VIEW IF EXISTS analysis_affiliations;
CREATE VIEW analysis_affiliations AS
SELECT
    da.id AS affiliation_id,
    d.id AS document_id,
    d.ut,
    d.year,
    a.author_id,
    a.author_seq,
    da.address_position,
    da.organisation,
    da.country,
    da.address_raw
FROM DocumentAffiliation da
JOIN Document d ON da.document_id = d.id
LEFT JOIN Authorship a ON da.authorship_id = a.id;

DROP VIEW IF EXISTS analysis_document_categories;
CREATE VIEW analysis_document_categories AS
SELECT
    dc.id AS document_category_id,
    d.id AS document_id,
    d.ut,
    d.year,
    dc.category,
    dc.category_type
FROM DocumentCategory dc
JOIN Document d ON dc.document_id = d.id;

DROP VIEW IF EXISTS analysis_cited_references;
CREATE VIEW analysis_cited_references AS
SELECT
    cr.id AS cited_reference_id,
    d.id AS document_id,
    d.ut,
    d.year,
    cr.ref_seq,
    cr.cited_first_author,
    cr.cited_year,
    cr.cited_source,
    cr.cited_doi,
    cr.reference_raw
FROM CitedReference cr
JOIN Document d ON cr.document_id = d.id;
