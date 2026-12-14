# Batch overlap and worker tuning

## Optional controls in v0.20.0

For a run that already keeps Earth Engine supplied, leave the three new controls off. Existing download, transfer, ingestion, disk and staging limits continue to apply. None of these options changes the selected NASA files or the membership of a mosaic.

| Control | When it helps | Cost or limitation |
| --- | --- | --- |
| **Process → Adaptive NASA downloads** | Downloads compete with uploads on a slow connection. Requires Fully automatic, one batch ahead and verified group processing. | When the upload backlog grows, NASA requests can shrink to a quarter of the configured thread count, with at least one file. This can delay preparation on fast connections. |
| **Process → Retry held extraction and mosaic groups once after other batches** | A local read or mosaic failure names specific planned files. The worker revisits the affected window after ordinary work, using the existing plan and reusable receipts. | Adds one bounded attempt per affected window. An unreadable input may fail again. A persistent failure remains visible in the recovery queue. |
| **Cloud → Count other projects’ objects toward the automatic staging cap** | Separate runs use a common bucket. A listing adds other live objects to this project's own byte reservations, counting a matching generation once. | Needs permission to list objects. Requests can cost money and take time. A worker can reuse a listing for up to 30 seconds. Competing computers can upload between checks. |

With adaptive downloads, the target queue size is the smaller of the concurrent Cloud transfer and active EE ingestion limits. When no TIFF is waiting, the downloader prioritizes up to that many small complete groups, then returns to chronological order. At twice the target it narrows subsequent NASA requests. When the backlog falls to half the target, ordinary request sizes resume. The one-writer limit during early cleanup still applies.

For a combined staging budget across two computers, divide the available capacity between the projects and allow for other objects and manual uploads. Each controller has its own queue. The shared bucket option cannot reserve space atomically across machines. It never removes another project's objects.

## Reading the verification results

The saved NASA plan supplies the expected preferred filenames and checksums. Each mosaic requires its complete group, including any inputs with no usable water elevation. A valid input can be covered by a better-quality observation where files overlap. A count of valid sources does not tell you how many pixels each source contributed.

SWOTFlow checks the EE revision, source digest, TIFF digest, submitted properties and acquisition times. It compares both band grids with the saved local CRS, dimensions and six affine transform coefficients. Older projects can use the existing mosaic ledger. This catches a displaced grid but cannot detect shifts inside an unchanged grid or certify pixel values. A mismatch retains the affected copies for review. Do not start a second upload to resolve a discrepancy.

**Statistics → Project integrity** uses saved evidence and shows the inventory timestamp. A confirmed ingestion can still have outstanding bucket cleanup. Use **Cloud → Sync EE / clean verified copies** to refresh the evidence and retry eligible deletions with cleanup enabled. **Compare collections…** separately reads the full metadata for two collections. Images without a usable source digest are counted as excluded. A match indicates the same recorded inputs, and a matching TIFF digest gives additional evidence about the submitted bytes.

## Download during zone cleanup

In **Process**, select automatic upload, **Prepare one batch ahead on disk during Cloud uploads**, verified group processing and intermediate cleanup. For zone/hemisphere grouping, **Download next zone batch during verified cleanup (one writer)** optionally starts the next untouched window's ordinary NASA download while the previous window removes verified intermediate files. It starts disabled. Half-month, calendar-month and longer windows use the same rule.

Early transfer prioritizes complete date/pass groups that fit within eight originals and 256 MiB. Other groups keep their place in the saved catalogue. Each early download must fit above the configured free-space reserve. Raising the reserve leaves less room for preparation.

Select **Also prepare and upload complete groups during cleanup** to let the next batch use GDAL and the existing uploader while the previous batch removes its raw and extracted files. This starts disabled. Lite checks that the two source lists are disjoint, the previous batch has verified its mosaics, and the next batch has sufficient estimated working space. It uses one early download writer and one local processing worker while cleanup is active. The usual worker settings resume after cleanup. If a batch cannot overlap safely it follows the normal sequence.

Each mosaic still needs the entire planned source group. The uploader applies the project's Cloud staging and ingestion limits. Statistics records pending local cleanup separately from confirmed EE source coverage. After interruption, Start / Resume uses the existing stage receipts to finish pending cleanup. A cleanup warning retains the affected files for inspection and retry.

Disk contention depends on file size and other activity. Compare total elapsed time across similar windows on your own drive. The Statistics setting reports whether the option is available and selected. The download stage history includes the head start in seconds and the count and bytes of new files already verified when ordinary processing took over. This interval can overlap the preceding cleanup. Actual downloaded files and verified EE coverage still come from the normal receipts.

The **Preparation window** controls how dates are packed for one selected UTM zone/hemisphere. **Calendar month** starts a fresh window each month. **Calendar year** starts one each year. Lite can split either window at the target mosaic count or source size, keeping a single acquisition day together. NASA catalogue searches can span a year even when processing is monthly.

**Extract and mosaic verified groups while NASA downloads continue** starts enabled for both processing modes. Each mosaic needs all preferred sources for its date, cycle, pass and grid. Lite verifies the saved catalogue selection, checks the source bytes and can send complete groups to the existing extraction and mosaic workers while the next network transfer runs. A missing input holds its own group. Resume reuses verified mosaics, including those finished before a stop.

In **Process**, select **Fully automatic** and optionally enable **Prepare the next batch while EE ingests the previous one**. The same controls apply to tile and zone/hemisphere grouping. The unfinished-batch limit appears when overlap is enabled. Existing projects default to sequential behavior. Manual preparation ignores this option.

With ingestion overlap alone, Lite starts preparing the next batch after it finishes Cloud transfers and saves the previous batch’s ingestion task IDs. To prepare locally during those transfers, enable the additional one-batch option below.

**Maximum unfinished ingestion batches** defaults to 2 (range 1–8). This is separate from **Maximum active EE ingestions** and **Concurrent Cloud transfers**. The uploader may need to wait for earlier ingestions within a large batch to respect the EE limit. The benefit therefore depends on batch size, available work and ingestion time; no fixed speedup is promised.

Before preparing more data, the scheduler polls saved operations, cleans verified copies, and enforces the unfinished-batch cap. If local storage is tight, it waits for recorded ingestions and attempts guarded cleanup before pausing. Existing complete-day/source-byte limits, free-space reserve, prepared-mosaic cap and staging-byte cap remain in effect. A single oversized file is never silently allowed past the bucket cap.

At the end, the app verifies the remaining tasks. Stop or a monitoring timeout retains pending files, task IDs and exact source checksums. Resume reconciles those tasks before deciding whether any work needs replay. Failed/uncertain ingestion is not proof of corrupt source data and is not successful completion. It remains visible for review and recovery. Statistics keeps the full requested period incomplete until every expected source has matching EE evidence.

Cloud copies are checked/deleted during upload and between local batches. If ingestion finishes during a long local processing stage, deletion can wait until that stage/batch yields control. This mode does not promise instant bucket deletion, nor does it raise the staging cap or enable paid services. Local mosaics still require confirmed ingestion and matching provenance; no routine full pixel comparison is added.

### Prepare one batch ahead on disk

In Fully automatic mode, select **Prepare one batch ahead on disk during Cloud uploads** to send each finished mosaic while other groups are processing or being cleaned. The option defaults to off. For example, with monthly batches the app can be publishing September while October prepares locally. When a TIFF is ready, Lite checks its bytes, processing settings, extraction receipts and complete planned NASA source list. One Cloud publisher handles ready mosaics and reserves space for each entire file before transfer.

Ready TIFFs wait on local disk when a limit is reached. The configured staging cap (3 GiB by default) includes reserved and uploaded bytes. The streaming queue can reserve one extra TIFF beyond the configured EE slots, subject to the byte cap. Following verified ingestion, the publisher can remove the matching bucket generation and reuse the space. The next batch can prepare during these transfers. Network speed, local preparation and EE scheduling determine the actual gap between submissions.

Statistics → Tiles and dates → Processing batches lists ingesting and verified mosaics separately from the local stage. Stop ends new admissions while active transfers settle. Resume checks recorded operations and completes outstanding local stages and cleanup, including when EE has already verified the full batch.

When an individual NASA input fails to download or extract, its entire date/pass mosaic waits. Other complete mosaic groups in the same window can finish. Lite retries missing downloads once after the other windows. Statistics lists the affected originals under Files and lineage. A catalogue change or a conflicting source receipt requires review before publication.

A temporary bucket transfer gets at least three initial attempts. Each later batch publisher can retry one eligible interrupted transfer from an earlier batch, using the same ingestion request ID and any reusable transfer session. Repeated interruptions introduce a 5–60 minute backoff. The final catch-up pass handles outstanding work. Files with active or uncertain EE submissions go through reconciliation. A TIFF that cannot fit under the staging cap waits on disk. A matching Earth Engine ingestion receipt is still required for final mosaic cleanup.

## Worker controls

If EE returns a temporary error during a submission with a saved request ID, Lite reconciles the asset and retries that same request. After the initial attempts, the next publisher can try again while other files use the remaining slots. The unresolved request still reserves one ingestion slot and its staged bytes. An ambiguous legacy submission without a proven request ID needs review. Verification and cleanup require the matching EE asset.

| Control | What it means | How to tune |
|---|---|---|
| Parallel downloads | Concurrent NASA file downloads inside a network batch | 30 is supported; begin with 8–16 and compare throughput/errors before raising it. |
| NASA network batch size | Number of files handed to one download call | 50 files does not mean 50 simultaneous transfers. Keep this at least as large as the desired download concurrency when enough files are available. |
| Extraction workers | Separate processes extracting independent originals | Four is supported; increase only with enough RAM, CPU and disk throughput. |
| Mosaic workers | Separate processes building independent date/cycle/pass/grid mosaics | Four is supported when four groups are ready. One mosaic still uses one worker; a batch with only one group cannot use four. |
| Concurrent Cloud transfers | Files being sent to the bucket at once; 1–16 | Try 4, then 8. Use 16 only if measured throughput improves without retries, RAM/disk pressure or exceeding the selected staging budget. |
| Maximum active EE ingestions | Outstanding ingestions admitted by the app | Independent of transfers; keep the current setting until measured server behavior supports increasing it. The server may queue admitted tasks. |
| Maximum unfinished ingestion batches | Batches allowed to remain unfinished across local preparation | Two is a conservative starting point; additional batches retain more work and require more storage. |

The workers share bandwidth, CPU and disk. Downloads can overlap extraction or mosaic workers when group processing is enabled. Extraction and mosaicking use successive stages for each group of ready files. Lossless mosaic compression uses one codec thread per worker.

Change worker/overlap settings between runs, then Resume. These are scheduling settings, not scientific settings, so they do not trigger reprocessing of valid receipts. Keep project records and all unverified data. Do not replace application files underneath a running job.

Validation includes deterministic two-batch scheduling, pending/failed task recovery, interruption/Resume, Statistics, guarded cleanup and concurrent-transfer tests. Network transports are simulated in regression tests; those tests establish behavior, not real-world speed or Cloud billing. Measure throughput on the intended machine before adopting high worker counts for continental production.
