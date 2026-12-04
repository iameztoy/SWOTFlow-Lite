"""Ordinary image ingestion: retain the TIFF grid, mask, bands and metadata."""
from datetime import datetime, timezone
from swotflow.earthengine.uploader import compact_upload_properties
from swotflow.verification.pipeline import ingestion_properties


ORBIT_PROPERTIES = ("swot_cycle_id", "swot_pass_id")


def orbit_id_manifest(manifest, numeric):
    """Encode the two three-digit SWOT identifiers for this destination's EE schema."""
    properties = dict(manifest["properties"])
    for key in ORBIT_PROPERTIES:
        if key not in properties:
            continue
        value = properties[key]
        if isinstance(value, str) and not numeric:
            continue
        if type(value) is int and 0 <= value <= 999:
            number = value
        elif isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdecimal():
            number = int(value)
        else:
            raise ValueError(f"{key} must be a three-digit SWOT identifier to change its Earth Engine type.")
        properties[key] = number if numeric else f"{number:03d}"
    return {**manifest, "properties": properties}


def submitted_manifest(row):
    """Use the payload frozen with the request ID, including pre-upgrade requests."""
    if "submitted_numeric_orbit_ids" not in row:
        return row["manifest"]
    return orbit_id_manifest(row["manifest"], row["submitted_numeric_orbit_ids"])


def timestamp(text):
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def build_manifest(config, item, parsed, row):
    if parsed.status != "METADATA_PARSED":
        raise ValueError("Cloud upload requires parsed SWOT acquisition metadata.")
    policy = config.upload.pyramiding_policy
    allowed = {"MEAN", "SAMPLE", "MODE", "MIN", "MAX"}
    default = (policy.default or "MEAN").upper()
    if default not in allowed or set(policy.per_band) - {"b1", "b2"}:
        raise ValueError("Unsupported pyramiding policy or band name; expected b1 (WSE) and b2 (quality).")
    bands = []
    for i, band in enumerate(("b1", "b2")):
        selected = str(policy.per_band.get(band, default)).upper()
        if selected not in allowed:
            raise ValueError("Unsupported band pyramiding policy: " + selected)
        bands.append({"id": band, "tilesetId": "raster", "tilesetBandIndex": i, "pyramidingPolicy": selected})
    manifest = {"name": item.asset_id, "tilesets": [{"id": "raster", "sources": [
        {"uris": [f"gs://{row['bucket']}/{row['object']}"]}]}], "bands": bands,
        "properties": {**compact_upload_properties(parsed), **ingestion_properties(row["receipt"])}}
    if config.metadata.add_start_time and parsed.start_time:
        manifest["startTime"] = timestamp(parsed.start_time)
    if config.metadata.add_end_time and parsed.end_time:
        manifest["endTime"] = timestamp(parsed.end_time)
    # No CRS/transform override, resampling, missingData override, or external_image.
    # Ordinary ingestion reads embedded GeoTIFF georeferencing and masks, like browser upload.
    return orbit_id_manifest(manifest, config.cloud.numeric_orbit_ids)
