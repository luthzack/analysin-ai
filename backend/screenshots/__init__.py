"""Chart screenshot ingestion (T-SS1): image validation and content-addressed storage.

Screenshots are validated by decoding their bytes with Pillow and stored as
`<storage_dir>/<sha256>.<ext>`. Nothing here performs vision/OCR or analysis.
See docs/SCREENSHOTS.md.
"""
