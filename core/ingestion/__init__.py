"""
Admin data ingestion: Datasets, Refreshes, Uploads and jobs.
Design: docs/admin-ingestion.md.
"""
import importlib

# Modules that register Datasets with core.ingestion.datasets.register.
DATASET_MODULES: list = [
    "core.ingestion.calendar_datasets",
]


def load_datasets() -> None:
    """Import every Dataset module so the registry is complete. The API and the
    worker both call this, so they see the same Datasets."""
    for module in DATASET_MODULES:
        importlib.import_module(module)
