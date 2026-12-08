"""Data layer: workbook loader, validated schemas and the repository interface.

The Excel workbook is the read-only seed. Runtime code talks only to the ``Repository`` interface, so the
SQLite implementation can later be swapped for Postgres or a distributor-management (DMS) API (decision D11).
"""
