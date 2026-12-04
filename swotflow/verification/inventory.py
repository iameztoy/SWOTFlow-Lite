"""Integrity checks shared by live Earth Engine listings and saved snapshots."""
from __future__ import annotations


class InventoryError(ValueError):
    """A collection listing is unsafe to use for accounting or cleanup."""


class UnstableListing(InventoryError):
    """A fresh read from the first page may resolve this pagination failure."""


def validate_children(collection: str, assets: list[dict]) -> None:
    """Require one record per direct child before the listing can count as evidence."""
    parent = collection.rstrip("/")
    seen = set()
    for asset in assets:
        asset_id = asset.get("id") if isinstance(asset, dict) else None
        if not isinstance(asset_id, str) or not asset_id:
            raise InventoryError(f"EE inventory for {parent} contains a record without an asset ID.")
        directory, _, leaf = asset_id.rpartition("/")
        if directory != parent or not leaf:
            raise InventoryError(f"EE inventory returned {asset_id!r} outside the selected collection {parent!r}. "
                             "Check the destination collection and sync EE again.")
        if asset_id in seen:
            raise UnstableListing(f"EE inventory listed {asset_id!r} more than once in {parent!r}.")
        seen.add(asset_id)
