# SWOTFlow user guide

[Back to SWOTFlow](../README.md) · [Release history](../CHANGELOG.md)

For a first run, try one tile and a short date range. Review the catalogue and prepare a local mosaic before scaling up or sending files to Earth Engine.

## Start a project

| I want to… | Where to start |
| --- | --- |
| Install SWOTFlow or update a previous Lite installation | [Windows setup](lite-setup.md#first-installation) · [Apple Silicon Mac setup](../macos/README.md) · [Update an existing installation](lite-setup.md#updating-the-application) |
| Select an area, dates and NASA inputs | [Create a plan](lite-setup.md#project-and-plan) · [Choose tiles on the map](lite-setup.md#selecting-your-tiles) |
| Start over with the same settings | [Export and import settings](lite-setup.md#reuse-project-settings) |
| Combine bands in one UTM zone | [Grouping by hemisphere](lite-setup.md#optional-native-zonehemisphere-mosaics) · [Preparation windows](lite-setup.md#zone-processing-in-the-process-tab) |
| Understand the output files | [Mosaic names and source counts](lite-setup.md#reading-a-mosaic-filename) · [Lossless compression](mosaic-compression.md) |
| Manage disk space and processing speed | [Storage and cleanup](lite-setup.md#storage-and-cleanup) · [Batches and workers](batch-overlap.md) |

## Publish to Earth Engine

1. [Configure a bucket and destination collection](cloud-upload-setup.md), then [sign in with Google](lite-setup.md#sign-in-with-a-google-user-account).
2. Choose [automatic uploads](lite-setup.md#fully-automatic-route) or [upload TIFFs through Cloud Console](lite-setup.md#manual-browser-upload-route).
3. [Check the results and costs](cloud-upload-setup.md#9-review-the-pilot-before-scaling) before increasing the number of tiles or dates.

## Check or continue a run

- [Read the progress bar](lite-setup.md#reading-run-progress) and [check Statistics, including individual updates](lite-setup.md#statistics-and-recovery).
- [Review missing inputs, Earth Engine verification and cleanup](batch-overlap.md#reading-the-verification-results).
- [Recover interrupted transfers](lite-setup.md#recover-staging-after-an-interrupted-automatic-run) or [troubleshoot Cloud errors](cloud-upload-setup.md#troubleshooting).
- [Move the project to another computer](project-transfer.md) with its processing history.

## Background

[Processing engine](../ORIGIN.md) · [Map data](../spatial_presets/README.md) · [Early validation results](lite-validation.md)

The application is called **SWOTFlow**. The repository and Windows launchers keep the earlier **Lite** name. Some older reference files in the repository describe the full GeeUp application. The guides above cover the SWOTFlow interface.
