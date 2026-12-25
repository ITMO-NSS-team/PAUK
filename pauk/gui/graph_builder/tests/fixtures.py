from pauk.cache.tests.fixtures import complete_snapshot


def sample_db() -> dict[str, list]:
    return complete_snapshot({
        "persons": [
            {"id": "A1", "first_name_ru": "Иван", "second_name_ru": None, "surname_ru": "Иванов",
             "first_name_en": "Ivan", "second_name_en": None, "surname_en": "Ivanov",
             "name_ru": "Иванов Иван", "name_variants": [], "degree": "к.т.н.", "github": "ivanov", "orcid": None,
             "openalex_id": "A123", "google_scholar": None, "email": "ivanov@itmo.ru",
             "affiliations": '[{"name": "ITMO"}]',
             "created_at": "2026-08-14T10:23:45.123Z", "updated_at": "2026-09-01T08:00:00.5Z"},
        ],
        "publications": [
            {"id": "P1", "title": "Т" * 250, "journal": "Ж", "doi": "10.1/x",
             "publication_date": "2024-01-01", "year": 2024, "has_code": True, "code_url": '["https://x"]',
             "type": "article", "fields": ["Computer Science"], "funding": "[]", "versions": "[]",
             "openalex_url": "https://openalex.org/W1", "abstract": "Абстракт"},
        ],
        "repositories": [
            {"id": "R1", "name": "repo", "url": "https://x", "description": "Описание", "stars_num": 5,
             "has_readme": True, "license": "MIT", "contributors": ["ivanov"], "owner_type": "user"},
        ],
        "departments": [{"id": "d1", "name_ru": "Кафедра", "name_en": "Dept"}],
        "authorship": [{"pid": "P1", "per": "A1", "position": 2, "is_corresponding": True}],
        "person_depts": [{"per": "A1", "did": "d1"}],
        "pub_depts": [{"pid": "P1", "did": "d1"}],
        "repo_pubs": [{"rid": "R1", "pid": "P1"}],
        "repo_persons": [{"rid": "R1", "per": "A1", "role": "maintainer"}],
        "repo_depts": [{"rid": "R1", "did": "d1"}],
    })
