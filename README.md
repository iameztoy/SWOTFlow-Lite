# SWOTFlow

Build **100 m water surface elevation mosaics** from NASA’s SWOT observations of rivers, lakes and reservoirs. Save GeoTIFFs for your GIS or publish a time series to **Google Earth Engine**.

**[Download v0.23.2 (ZIP)](https://github.com/iameztoy/SWOTFlow-Lite/archive/refs/tags/v0.23.2.zip)** · [Windows](#start-on-windows) · [Mac](macos/README.md) · [User guide](docs/README.md) · [Releases](CHANGELOG.md)

<p align="center">
  <img src="docs/swotflow-home.png" width="760" alt="SWOTFlow Home on Windows. A satellite scans a winding river at sunset. Open an existing project, create one or import a checkpoint.">
</p>

Choose tiles on the map and set a date range. SWOTFlow checks each input, preserves the original UTM grid and keeps elevation and quality flags together. Resume interrupted runs and trace each mosaic back to its NASA files.

## Start on Windows

[Setup requirements](docs/lite-setup.md#first-installation) include 64-bit Python 3.11 or 3.12 with Tkinter and a separate GDAL environment with NetCDF support.

1. Extract the ZIP and open PowerShell in the folder containing the setup script.
2. Run `.\Setup_SWOTFlow_Lite.ps1` once. Open `Start_SWOTFlow_Lite.cmd` to launch the app.
3. Choose **New project** and save your data outside the app folder. [Plan your first run](docs/lite-setup.md#project-and-plan) or [configure Earth Engine uploads](docs/cloud-upload-setup.md).

## New in [v0.23.2](https://github.com/iameztoy/SWOTFlow-Lite/releases/tag/v0.23.2) · Mosaic recovery

When part of a batch is waiting for NASA, SWOTFlow rechecks local files after verified cleanup. A missing or changed mosaic can [wait for Resume](docs/lite-setup.md#how-lite-handles-a-mosaic-proof-failure) while independent groups continue. Track held files in **Statistics → Project integrity → Recovery queue**.

Follow the [Mac setup guide](macos/README.md) to install and launch SWOTFlow from the same ZIP. Both platforms share the processing code. [Move a project](docs/project-transfer.md) to continue with its history or [reuse settings](docs/lite-setup.md#reuse-project-settings) to start fresh.

---

[NASA’s SWOT mission](https://science.nasa.gov/mission/swot/) · [100 m raster data](https://podaac.jpl.nasa.gov/dataset/SWOT_L2_HR_Raster_100m_D) · [SWOT resources at PO.DAAC](https://podaac.jpl.nasa.gov/SWOT)
