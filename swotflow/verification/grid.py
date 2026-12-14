"""Compare native raster metadata only. Never fetch pixels or open a TIFF."""
import math
import re


def expected_grid(grid):
    """Normalize the existing GDAL receipt. Older band-count-only records lack a grid."""
    if not grid or not {"crs", "width", "height", "transform"}.intersection(grid):
        return None
    try:
        # GDAL writes projected WKT1 or WKT2 with the projected EPSG authority last.
        crs = grid["crs"].strip()
        match = re.fullmatch(r"EPSG:(\d+)", crs, re.I) or re.search(
            r'(?:AUTHORITY|ID)\s*\[\s*"EPSG"\s*,\s*"?(\d+)"?\s*\]\s*\]\s*$', crs, re.I)
        if not match or grid.get("bands") != 2:
            raise ValueError
        code = int(match[1])
        if code // 100 not in (326, 327) or not 1 <= code % 100 <= 60:
            raise ValueError
        transform = list(grid["transform"])
        if len(transform) != 6 or not all(type(v) in (float, int) and math.isfinite(v) for v in transform):
            raise ValueError
        dims = {k: grid[k] for k in ("width", "height")}
        if any(type(n) is not int or n <= 0 for n in dims.values()):
            raise ValueError
        return {"crs": f"EPSG:{code}", "transform": transform, **dims}
    except (AttributeError, TypeError, KeyError, ValueError, OverflowError) as exc:
        raise ValueError("Incomplete or invalid native mosaic grid receipt. Retain the TIFF for review.") from exc


def check_grid(expected, asset):
    """Require the same CRS, extent and pixel origin for both WSE and quality."""
    if expected is None:
        return
    try:
        bands = asset["bands"]
        if [b["id"] for b in bands] != ["b1", "b2"]:
            raise ValueError
        for band in bands:
            grid = band["grid"]
            affine = grid["affineTransform"]
            # EE may omit zero-valued transform coefficients.
            transform = [affine.get(key, 0) for key in
                         ("translateX", "scaleX", "shearX", "translateY", "shearY", "scaleY")]
            if (grid["crsCode"] != expected["crs"]
                    or any(grid["dimensions"][k] != expected[k] for k in ("width", "height"))
                    or len(expected["transform"]) != 6
                    or any(type(v) not in (float, int) or not math.isclose(v, local, rel_tol=0, abs_tol=1e-7)
                           for v, local in zip(transform, expected["transform"]))):
                raise ValueError
    except (AttributeError, TypeError, KeyError, ValueError, OverflowError) as exc:
        raise ValueError("EE grid differs from the local mosaic or is incomplete. Retain both copies and review CRS, dimensions and alignment.") from exc


def matches_grid(expected, asset):
    try:
        check_grid(expected, asset)
        return True
    except ValueError:
        return False
