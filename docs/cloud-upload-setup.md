# Publish SWOTFlow mosaics to Google Earth Engine

SWOTFlow stages GeoTIFFs in a private Google Cloud Storage bucket and imports them into an Earth Engine (EE) image collection. Once it verifies an image, it can remove its temporary bucket copy. The Earth Engine asset remains available.

Start with a small area and a few dates. Check the images, cleanup and charges before running a larger job. To make local GeoTIFFs only, follow the [project guide](lite-setup.md#project-and-plan).

## 1. Understand the three names

- **Cloud project ID:** the Google Cloud project used for API calls and billing, for example `my-swot-project`. It is not the project's display name or number. Normally use the same project that owns your EE collection.
- **Bucket name:** a globally unique storage container, for example `my-swot-project-staging-2026`. A bucket name contains no `gs://` prefix or folder path in the SWOTFlow form.
- **EE collection:** the destination for completed images, such as `projects/my-swot-project/assets/SWOTFlow_cloud_pilot`. Bucket storage and EE assets are separate copies with separate quotas.

A "prefix" is a folder-like part of an object name inside a bucket. Keep the prefix suggested by SWOTFlow. SWOTFlow adds its own project owner and revision identifiers below it.

## 2. Select a project and set up billing

1. Open [Google Cloud Console](https://console.cloud.google.com/) with the Google account you use for Earth Engine.
2. Use the project selector at the top. Select your existing EE project, or create a new project if your institution requires separation. Write down the **project ID**.
3. Open **Billing**. If there is no account, choose the option to create a billing account, enter the requested country/business and payment details, and link it to the selected project. A personal self-service account normally needs a supported payment method, often a credit/debit card; available methods depend on your country. Your organisation may provide an existing billing account instead.
4. Enter payment information only on Google's website. SWOTFlow does not need, store or request your card details.

[Billing account documentation](https://docs.cloud.google.com/billing/docs/how-to/manage-billing-account) and [payment methods](https://docs.cloud.google.com/billing/docs/how-to/payment-methods).

## 3. Set a budget alert before testing

Open **Billing > Budgets & alerts**, create a small budget scoped to this project, and enable email notifications at thresholds such as 50%, 90% and 100%. Choose an amount you are comfortable monitoring. **A budget alert is not a hard spending limit**, and billing information can arrive later than usage. SWOTFlow's staging limit controls its own queued bytes, not your total Google bill or other applications.

[Google's budget instructions](https://docs.cloud.google.com/billing/docs/how-to/budgets).

## 4. Enable APIs and confirm Earth Engine access

In **APIs & Services > Library**, enable **Cloud Storage API** and **Earth Engine API** for your selected project if they are not already enabled. Confirm that the project is registered for Earth Engine and that the account can write to the intended collection. Retain your legitimate noncommercial registration if applicable; paying for Cloud Storage does not by itself require buying an EE commercial plan. Noncommercial eligibility and quotas still apply.

[EE project registration](https://developers.google.com/earth-engine/guides/access) and [noncommercial use](https://developers.google.com/earth-engine/guides/noncommercial_tiers).

## 5. Create a dedicated temporary bucket

In the Console, open **Cloud Storage > Buckets > Create**. This bucket should contain only SWOTFlow staging copies.

- Choose a globally unique, non-sensitive name and note it.
- Choose **Region**, initially `us-central1` (Iowa) if your institution permits US storage. Confirm regional transfer pricing before large uploads; the app does not assume that every bucket-to-EE transfer is free.
- Select **Standard** storage. Do not use Nearline, Coldline, Archive or Autoclass for short-lived staging.
- Keep **Public access prevention** enabled and choose **Uniform** access. Do not grant access to `allUsers`.
- Keep object versioning **off**. Do not configure a retention lock, default object holds or automatic age-based deletion rules. Such rules could remove inputs before a queued ingestion finishes, or prevent prompt removal.
- Review **soft delete** explicitly. Google commonly enables a seven-day retention policy for deleted objects. For this dedicated disposable staging bucket, you can disable it to avoid paying for retained deleted copies. Only do this if you accept that deleted staging objects cannot be recovered from the bucket. Local pending/failed TIFFs remain protected by SWOTFlow.

The Cloud check rejects incompatible storage/retention/lifecycle settings and warns about soft delete/versioning. It does not change these bucket settings for you.

[Bucket creation](https://docs.cloud.google.com/storage/docs/creating-buckets), [soft delete](https://docs.cloud.google.com/storage/docs/soft-delete), [storage pricing](https://cloud.google.com/storage/pricing).

## 6. Check permissions

For a personally owned project, your account may already have the required permissions. For an institutional project, ask its administrator for scoped access:

- On the staging bucket: create, read and delete objects, plus `storage.buckets.get` so SWOTFlow can inspect bucket settings. One possible combination is **Storage Object User** plus **Storage Legacy Bucket Reader**, limited to this bucket. An administrator can instead use a custom role with only the required permissions.
- On the EE project: **Earth Engine Resource Writer** (`roles/earthengine.writer`) and **Service Usage Consumer** (`roles/serviceusage.serviceUsageConsumer`), or equivalent existing permissions. The target collection must allow this account to create images.
- Billing setup/API enablement may require separate administrator permissions; ordinary daily uploads do not need project-wide Owner access.

Use the same account for Cloud and EE. Do not create or download a service-account key for this initial desktop setup. ChromeDriver is not used by the Cloud backend; your organisation's proxy/network policies still apply.

[EE access roles](https://developers.google.com/earth-engine/guides/access_control) and [Cloud Storage roles](https://docs.cloud.google.com/storage/docs/access-control/iam-roles).

## 7. Choose the destination before planning

Create an empty **ImageCollection** in the Earth Engine Assets panel, for example `SWOTFlow_cloud_pilot`. Copy its complete asset ID. Use a separate data project and collection for a pilot.

1. In **Cloud**, enter the Google Cloud project ID, bucket name and full destination ImageCollection ID.
2. Check the automatic staging cap and select **Remove verified Cloud staging copies** if you want to delete temporary objects after verification.
3. For a new collection, leave **Use numeric cycle and pass IDs** off to keep three-digit text values such as `018`. Choose **Project → Save settings**.

A saved plan fixes the destination. To upload to a different collection after planning, start a separate project in a new data folder. If Earth Engine reports that an existing collection expects FLOAT64 for cycle and pass IDs, enable the numeric option, save settings and use **Start / Resume**. A confirmed failed task can reuse its verified local mosaic.

## 8. Sign in and publish a small batch

Select **Cloud → Sign in with Google** on the computer running SWOTFlow. Choose the account with access to the bucket and collection, approve the request and return to the app. Choose **Check Cloud access**. No Google Cloud CLI installation or JSON key is needed. [How Google sign-in works](lite-setup.md#sign-in-with-a-google-user-account)

Choose the route that fits the files you have.

| Starting point | Action |
| --- | --- |
| New acquisitions | Choose **Fully automatic upload and Earth Engine ingestion** in **Process**, then [plan and start the run](lite-setup.md#project-and-plan). |
| Local TIFFs prepared by this project | Choose **Cloud → Upload ready local mosaics**. |
| TIFFs uploaded through Cloud Console using a manual batch plan | Choose **Cloud → Import / Resume bucket batch** with the corresponding plan. [Manual upload instructions](lite-setup.md#manual-browser-upload-route) |

SWOTFlow includes the acquisition times, processing versions, source counts and provenance identifiers in the [Earth Engine ingestion manifest](https://developers.google.com/earth-engine/guides/image_manifest).

## 9. Review the pilot before scaling

Check the Cloud queue and **Statistics → Project integrity**. A file in the bucket or a task marked **INGESTING** still needs verification. SWOTFlow checks the expected Earth Engine asset, bands, times, metadata and source records. The native grid check uses band metadata without fetching the pixels. [Read the verification results](batch-overlap.md#reading-the-verification-results)

Review **Billing > Reports** for actual storage, operations and any regional data-transfer charges after they appear. Check whether deleted objects are soft-deleted or retained by versioning. Only then expand to a larger batch.

Filter the report to your project and **Cloud Storage**, and group by **SKU** to distinguish storage, operations, replication and transfer. Usage costs are typically available within one day but can take longer than 24 hours; an empty report immediately after a test does not prove zero charges. Disabling soft delete affects future deletions only: already soft-deleted objects retain their original expiry. US multi-region replication charges are separate from storage duration. See [billing reporting delays](https://docs.cloud.google.com/billing/docs/how-to/resolve-issues) and [Storage pricing](https://cloud.google.com/storage/pricing).

## 10. Extend a project with new dates or tiles

1. Open the original project and keep its destination and grouping. In **Project**, extend the dates or select the additional tiles and choose **Save settings**.
2. Choose **Process → Catalogue / plan**. Review the new acquisitions before starting. If the change would alter an existing grouped mosaic, follow the [grouping guidance](lite-setup.md#optional-native-zonehemisphere-mosaics).
3. Choose **Start / Resume** to reuse verified work. Check **Statistics → Runs and updates → Update summary** for the files and mosaics added by this update.

For shorter waits between uploads, review [batch overlap and worker settings](batch-overlap.md). Set the local processing limits in **Process** and the transfer, ingestion and staging limits in **Cloud**.

## 11. Resume after an interruption

Keep the data folder, including its databases and `00_logs`. Open the same project on one computer. Use **Cloud → Sync EE / clean verified copies** to reconcile submitted tasks and review **Statistics → Project integrity**. Choose **Process → Start / Resume** to continue the run. For files staged through Cloud Console, use the saved plan with **Cloud → Import / Resume bucket batch**.

SWOTFlow records object checksums, generations, ingestion request IDs and task names. It checks uncertain submissions before retrying. An expired session may require a new transfer of an unfinished TIFF. A verified local mosaic marked **LOCAL_RETRY** is waiting for that transfer. [Recover interrupted staging](lite-setup.md#recover-staging-after-an-interrupted-automatic-run)

If you change computers, [transfer the project checkpoint](project-transfer.md) and sign in on the receiving computer. Keep only one working copy active.

## 12. Storage and cleanup

Back up the project databases and logs, including the Cloud transfer history. Local and Cloud cleanup have [separate controls](lite-setup.md#storage-and-cleanup). Keep the app open to check tasks and clean up verified copies.

For completed uploads, SWOTFlow checks the Earth Engine asset and deletes only the recorded generation of its staging object when cleanup is enabled. The interruption safeguard can also release a recoverable automatic transfer for local retry. Ambiguous submissions and replaced objects require review. Check for retained copies in Statistics.

The automatic staging cap covers this project's reservations and tracked copies. [Shared bucket accounting](batch-overlap.md#optional-controls-in-v0200) can include other live objects when enabled. Manual uploads, retained versions and transfer charges can still increase costs.

Storage cost is approximately the sum of each file's GiB multiplied by its hours in storage and the regional hourly rate. Continuous per-file ingestion lowers residence time compared with staging the entire continent first. Standard storage has no minimum storage duration, but requests, retention features and location-dependent transfers can add costs. Use [current Google pricing](https://cloud.google.com/storage/pricing) and the pilot bill rather than treating an estimate as a cap.

## Troubleshooting

- **Credentials not found / unauthorised:** repeat Sign in with Google on this computer using the authorized account and confirm EE project registration.
- **403 / permission denied:** check the roles in step 6, billing, APIs, collection access and institutional policies. Repeated retries cannot repair missing permissions.
- **Staging cap reached:** first reconcile completed EE tasks and clean their owned staging copies. Review failures, or increase the cap deliberately if the cost/storage tradeoff is acceptable. The app retains files rather than deleting pending inputs to make space.
- **EE task failed:** the file is not automatically assumed corrupted. Inspect the task error. Resume can reuse the staged object and create a new ingestion request only after a definitive failed operation.
- **Metadata/checksum/generation mismatch (BLOCKED):** retain both copies and review the discrepancy. Automatic overwrite is deliberately disabled. Do not repeatedly retry an unexplained mismatch.
- **Verified but staging retained:** check Cloud cleanup selection, object permissions, holds/retention and the cleanup detail. EE completion remains recorded even if bucket deletion fails.
