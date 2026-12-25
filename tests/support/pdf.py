import pymupdf


def make_pdf_bytes(*pages: str) -> bytes:
    """Create one page per text argument, or a single blank page."""
    with pymupdf.open() as doc:
        for text in pages or ("",):
            page = doc.new_page()
            if text:
                page.insert_text((72, 72), text)
        return doc.tobytes()
