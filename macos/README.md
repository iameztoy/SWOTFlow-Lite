# SWOTFlow on an Apple Silicon Mac

[Download the release ZIP](https://github.com/iameztoy/SWOTFlow-Lite/releases/latest) · [User guide](../docs/README.md) · [Move an existing project](../docs/project-transfer.md)

Use this guide for an M-series Mac, including an M4 Pro running macOS 15 Sequoia. Windows and macOS use the same release ZIP. The Mac scripts install the runtimes and open the same SWOTFlow desktop app. The map, NASA catalogue, extraction, UTM grouping, Cloud uploads, Resume, cleanup and Statistics all use the shared Python code.

## Install once

1. On the release page, expand **Assets** and download **Source code (zip)**. In Finder, double-click the ZIP and move the extracted folder to its permanent location, for example `~/Applications/SWOTFlow`. Choose a writable local folder. Keep your data projects elsewhere.
2. Open **Terminal** from Applications → Utilities. Type `cd ` including the space, drag the extracted folder from Finder into Terminal and press Return. You should be in the folder containing `README.md` and `macos`.
3. Run this command and wait for **Ready**.

```bash
bash macos/Setup_SWOTFlow.command
```

Setup checks for native Apple Silicon, verifies both the pinned [conda-forge micromamba package](https://anaconda.org/conda-forge/micromamba) and its executable, and installs the dependencies from conda-forge and PyPI. It creates a Python 3.12 desktop environment in `.venv` and a separate GDAL environment with netCDF support in `.conda/swot_gdal`. The package cache lives under `~/Library/Caches/SWOTFlow`. Allow several GB of space and an internet connection. Setup leaves system Python and your shell settings alone. You can run it again in the same folder after an interrupted package download.

## Open SWOTFlow

From the same Terminal window, run

```bash
bash macos/Start_SWOTFlow.command
```

For later launches you can double-click **macos → Start_SWOTFlow.command** in Finder if macOS allows it, or repeat the Terminal steps. Leave Terminal open until you quit SWOTFlow. If macOS displays a security warning, check the source and follow [Apple’s guidance for opening apps](https://support.apple.com/guide/mac-help/open-a-mac-app-from-an-unknown-developer-mh40616/mac). Keep system security protections enabled.

## Choose a starting point

- **New project.** Choose **Home → New project** and a separate local data folder, such as `~/SWOTProjects/FirstRun`. For a first check select one tile and a short period with available data. Use **Prepare locally**, authenticate NASA, run **Catalogue / plan** and review the plan before **Start / Resume**. Check the source counts and mosaics in **Statistics** before scaling up.
- **New project with familiar settings.** Use **Project → Import settings…** with an exported JSON file. Review the local GDAL path, dates, disk limits, automatic start and destination collection. A settings file starts a fresh history.
- **Continue a Windows project.** Follow the [checkpoint instructions](../docs/project-transfer.md). Use **Export for another computer** on the active machine and **Import project checkpoint** on the Mac. Use the same version on both if possible. Keep the sender parked, preserve the original Cloud destination and wait for the receiving Mac to reconcile pending work. Only one computer should run that project. Export a new checkpoint to transfer it back.

The **GDAL Python executable** field should point inside the installation at `.conda/swot_gdal/bin/python` or its resolved Python executable. If you need to choose it manually, press **Command–Shift–G** in the file dialog to enter the full path to the hidden folder.

### Sign in on the Mac

Choose **Process → Authenticate NASA**. Remembering the NASA sign-in is optional. For automatic publishing, use **Cloud → Sign in with Google** in your browser and then **Check Cloud access**. See [Cloud setup](../docs/cloud-upload-setup.md) for permissions and charges. The browser flow works without the Google Cloud CLI or a service-account key.

The login Keychain holds the encryption key for locally saved NASA credentials, Google refresh tokens and resumable upload URLs. If prompted, review the requesting Python application and grant access only to the installation you trust. Sign-ins stay on this computer. If Keychain access is denied, unlock your login Keychain and try again.

## Starting settings for 24 GB of memory

For the first small run, try **8 NASA downloads, 2 extraction workers and 2 mosaic workers**. For Cloud publishing, start with **2 transfers, 2 active ingestions and 3 GiB staging**. Keep the preparation window adaptive. These are conservative starting values. Check free disk space in Finder before choosing limits. If about 780 GB is free, start with **100 GiB of retained mosaics** and **150 GiB of free space reserved**. Allow room for originals, intermediate rasters and any checkpoint ZIP. Local preparation can pause when the retained mosaic limit is reached.

Keep a MacBook connected to power with its lid open during long runs. SWOTFlow asks macOS to prevent idle system sleep while a desktop job runs. The display can sleep. Closing the lid, signing out or restarting can still interrupt work.

## Updates and troubleshooting

- When idle, use **Check for updates…** and keep launching from the original folder. One release updates both platforms. If you move the installed folder, install again in a fresh folder and reopen the external project. Check its GDAL path before resuming.
- If setup reports the wrong architecture, run `uname -m` in Terminal. It should print `arm64`. Use a native Terminal session. This installer targets Apple Silicon.
- If setup fails, keep the last error message. Check the connection to GitHub, conda-forge and PyPI. For a damaged environment, extract a fresh copy and run setup there. Do not copy a Windows `.venv`, a GDAL installation or credentials.
- To see the version selected by the updater, run `bash macos/Start_SWOTFlow.command --version` from the installation folder.
