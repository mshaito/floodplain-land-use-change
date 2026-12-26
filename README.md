# Floodplain Land Use Change — Streamlit

Adapted from **Detection of Floodplain Land Use Change Using Web-based Python Programming**, by Qianjin Zheng and Adnan Rajib, Hydrology and Hydroinformatics Innovation (H2I) Lab, University of Texas at Arlington.

The notebook is converted into one Streamlit application, retaining GFPLAIN250 and the USGS, NLCD and ESA/C3S data workflows and seven-class land-cover mappings.

## 1. Run on your computer (app owner / developer)

Use Python 3.11 or 3.12. In a terminal, navigate to the folder containing the two files `app.py` and `requirements.txt`.

```bash
python -m venv .venv
```

Activate the environment:
- Mac or Linux: `source .venv/bin/activate`
- Windows PowerShell: `.venv\Scripts\Activate.ps1`

Install the dependencies:
```bash
python -m pip install -r requirements.txt
```

Register for [Google Earth Engine](https://code.earthengine.google.com/register), enable the Earth Engine API on your Google Cloud project, and authenticate from your terminal:

```bash
earthengine authenticate
```

Then start the app:
```bash
streamlit run app.py
```

Configure your project privately in `.streamlit/secrets.toml` before launching the app:
```toml
EE_PROJECT = "your-earth-engine-enabled-project-id"
```

The app also accepts the service-account configuration below. Visitors never enter a Google account, Earth Engine project ID or key. For local testing, authenticated owner credentials can be used as shown above.

For ESA land cover, create a [Copernicus Climate Data Store (CDS)](https://cds.climate.copernicus.eu/) account, accept the satellite-land-cover dataset terms, and configure the CDS API with your own personal access token. For a local installation, you can follow the CDS instructions or use a local Streamlit secrets file (see below).

## 2. Deploy on Streamlit Community Cloud

1. Create a GitHub repository.
2. Commit **app.py** and **requirements.txt** to the repository root.
3. Go to [Streamlit Community Cloud](https://share.streamlit.io/) and choose to deploy an app.
4. Select your repository, branch and main file path `app.py`. Python 3.11 or 3.12 is recommended.
5. In your app's settings, configure **Secrets** before attempting to run an analysis.

### One-time owner authentication (not performed by visitors)

1. Register or select your Google Cloud project for Earth Engine and enable the [Earth Engine API](https://console.cloud.google.com/apis/library/earthengine.googleapis.com).
2. Open [Google Cloud service accounts](https://console.cloud.google.com/iam-admin/serviceaccounts) and create a service account in your project. Grant it the Earth Engine Resource Viewer role and Service Usage Consumer role as needed. If your organization prevents creation of private keys, ask its administrator for an approved server authentication method.
3. Create and securely download a JSON key for that service account, if your organization allows it.
4. In the Streamlit application settings, open **Secrets**, paste the key into the configuration below, and save.

See [Earth Engine service-account documentation](https://developers.google.com/earth-engine/guides/service_account). The application uses these credentials on the server for every visitor. It does not ask visitors to log into Google or type a project ID. All Earth Engine requests count against the configured project's applicable quotas or billing. Review quotas and applicable usage/data-source terms before public deployment, and consider access controls and rate limits for high traffic.

Example Streamlit secrets (replace all placeholders with your own values):
```toml
EE_PROJECT = "your-google-cloud-project-id"
EE_SERVICE_ACCOUNT_JSON = '''
{
  "type": "service_account",
  "project_id": "your-google-cloud-project-id",
  "private_key_id": "YOUR_KEY_ID",
  "private_key": "YOUR_PRIVATE_KEY_WITH_NEWLINE_ESCAPES",
  "client_email": "YOUR_SERVICE_ACCOUNT_EMAIL",
  "client_id": "YOUR_CLIENT_ID",
  "token_uri": "https://oauth2.googleapis.com/token"
}
'''
CDS_URL = "https://cds.climate.copernicus.eu/api"
CDS_KEY = "your-cds-personal-access-token"
```

In practice, paste the complete authorized service-account JSON, unchanged, between the triple single quotes. CDS settings are only required for ESA/C3S.

For local development, the same settings can be stored in **.streamlit/secrets.toml**. Never commit that file, Google Cloud service-account keys, or CDS access tokens to GitHub. The original notebook included a hardcoded CDS token; it was intentionally removed during conversion. If the token is real, revoke/rotate it before sharing the notebook publicly.

## 3. Use the application

1. Choose a study name. The app connects to Earth Engine automatically using the owner-configured server credentials.
2. Choose the land-use dataset and initial/final years.
3. Draw a polygon or rectangle on the map or upload a study boundary:
   - ZIP containing one complete polygon shapefile, or
   - all shapefile parts together (.shp, .dbf, .shx and .prj, with optional supporting parts), or
   - one GeoJSON.
4. Optionally select **Show floodplains on map** to preview the Earth Engine floodplain layer while drawing.
5. Click **Run floodplain analysis**.
6. Review area and percentage metrics and the map. Download the GIS results as one ZIP archive.

Year choices mirror the source notebook: USGS 1941–2000; NLCD 1985–2025; ESA/C3S 1992–2022. USGS/NLCD are for the conterminous United States. A source's actual available years are subject to its published products. The app requests categorical NLCD land cover for both years, including 2025; if the 2025 archive is not available, choose an earlier year.

## 4. Results and conversion differences

The ZIP contains the boundary and floodplain vector/raster files, two classified land-cover GeoTIFFs, the change GeoTIFF, change vectors (or an empty GeoJSON when no change exists), an interactive HTML map, a CSV summary and a raster-code/class legend.

- The original floodplain dataset and source-specific reclassification tables are retained.
- All rasters are aligned on a common 250-meter equal-area grid (EPSG:6933). The original notebook subtracted native-grid rasters and treated every pixel as 250 m × 250 m, even for datasets with different resolutions. The new area calculations use the actual grid's area and comparable-data coverage. Nearest-neighbor resampling preserves the categorical classes.
- The default change rule is **any class difference**, since land-cover class numbers are categories rather than an ordered measurement. To use the notebook's positive-class-difference rule, select that option in the sidebar. This retains its intended counting condition while applying the revised grid and nodata treatment, and is not intended to replicate every original numerical artifact.
- Unrecognized land-cover codes and missing data are treated as nodata. Final_Map.tif records 2 = detected change, 1 = comparable cells not counted as change, and 255 = nodata.
- The notebook's special 2025 NLCD fractional-imperviousness branch was replaced with the corresponding categorical-land-cover request because the same land-cover reclassification table cannot correctly classify impervious percentages.
- This conversion removes notebook magics, Colab file APIs, hardcoded paths/credentials, the GDAL Python bindings, and the ipyleaflet/geemap notebook interface. Each analysis uses a temporary working folder and its own result archive.

The new method is not numerically identical to the notebook; compare the results against reference study areas before use in research.

## 5. Troubleshooting and limitations

- **Earth Engine authentication:** The app administrator should check the server-side EE_PROJECT and EE_SERVICE_ACCOUNT_JSON settings, project registration, permissions, API enablement and GFPLAIN250 access. Visitors need no authentication. The application now shows a non-secret diagnostic reference in the error message and a fixed explanation in the server logs. The authentication diagnostic handler does not log raw provider authentication errors, private keys, access tokens or project IDs.

| Error reference | What the app owner should check |
|---|---|
| EE-101 | Configure EE_PROJECT with the registered project ID. |
| EE-102 | Paste the complete service-account JSON file into the triple-single-quoted secret; remove example placeholders. |
| EE-103 | Verify the service-account private key is complete and valid. |
| EE-104 | Add valid server-side service-account credentials, or configure application default credentials. |
| EE-105 | Verify that the Google service account and key are enabled and not revoked. |
| EE-106 | Enable the Earth Engine API. |
| EE-107 | Complete Earth Engine registration / eligibility for the project. |
| EE-108 | Review the service account's Earth Engine Resource Viewer and Service Usage Consumer roles. |
| EE-109 | Verify the Google Cloud project ID and access. |
| EE-110 | Review project quotas or rate limits. |
| EE-199 | Unclassified connection error; check project access and provider health. |

The error categories are best-effort based on the stage of initialization and known provider error patterns. They do not guarantee identification of every possible cause.

Floodplain retrieval uses the authenticated Earth Engine Python `ee.data.computePixels` API with an explicit 250 m equal-area grid and a single UInt8 band. The deployed service rejected the EPSG:6933 code, so the app now sends its complete WKT1 projection definition using the documented `crsWkt` field. If that projection is also rejected, it automatically downloads the same mask on an EPSG:4326 geographic grid, then reprojects it locally with nearest-neighbor resampling to the original EPSG:6933 250 m grid. The fallback may shift individual raster-edge classifications slightly relative to direct projection, but final pixel areas and alignment remain unchanged. This avoids a separate unauthenticated download request. The returned structured NumPy raster is written locally as a GeoTIFF. An authenticated GeoTIFF response is retried on the identical grid when NumPy encoding fails unexpectedly. Known permission, quota or extraction-size failures are not retried. Source GFPLAIN250 classification and the analysis resolution are unchanged; explicit alignment may shift the grid slightly relative to older results.

Additional non-secret floodplain extraction references:
- FP-201: dataset/asset access, empty source image or compute permissions.
- FP-202: request or computation size limit.
- FP-203: compute quota/rate limit.
- FP-204: other remote pixel-computation error.
- FP-205: returned pixel array format or shape is unexpected.
- FP-206: local raster write/storage error.
- FP-207: geometry preparation error.
- FP-208: Earth Engine rejected the fallback coordinate reference system.

These references appear in the app. On unclassified extraction errors, the owner-only Streamlit logs now also contain the failing API step, exception type and a scrubbed provider message. The app tries an authenticated one-pixel compute and counts source images intersecting the area when both binary formats fail unexpectedly. No raw provider diagnostic is displayed to visitors. Open the deployed app → Manage app → cloud logs and locate "Floodplain provider diagnostic". Review and redact any sensitive text before sharing a log excerpt.
- **USGS:** The source notebook depends on a Google Drive lookup-table archive. The owner must keep it readable, and the linked year-specific rasters must remain available.
- **NLCD:** The original MRLC full-raster archives can be very large. If a year is unavailable or the URL has changed, the analysis will not finish; use an available date or update the download URL in the app to the matching categorical land-cover archive.
- **ESA / CDS:** Check the token and dataset terms. The CDS request can be queued or take a long time. The app preserves the original notebook's dataset/version requests (pre-2016 v2_0_7cds, 2016 onward v2_1_1).
- **Large regions:** Earth Engine synchronous downloads have size/dimension limits. The app rejects large bounding boxes proactively for its authenticated computePixels request. USGS/NLCD/ESA downloads may contain full-extent source datasets even for a small study area and require significant time, disk space and memory. Streamlit Community Cloud may time out or exceed its resource limits. For substantial analyses use a local workstation or appropriately provisioned server. This workflow does not support AOIs across the antimeridian or beyond 86 degrees latitude.
- **No overlap:** The app requires both years to have recognized valid land-cover values within the selected floodplain.
- **Testing:** The converter was syntax-checked, Streamlit startup was tested, and the reclassification, change-mask, area-statistics and result archive were tested on synthetic data. Server-only authentication and direct pixel extraction were tested using mocked Earth Engine responses, including real SDK expression serialization with remote calls mocked, validation of the exact 250 m grid, GeoTIFF fallback, the full WKT request, geographic fallback with local reprojection, and output; live authenticated Earth Engine/CDS access and public deployment require owner configuration and have not been verified.

## References

- Nardi et al. (2019), GFPLAIN250m: https://doi.org/10.1038/sdata.2018.309
- Sohl et al. (2018), USGS historical dataset: https://doi.org/10.5066/F7KK99RR
- Sohl et al. (2018), USGS projections: https://doi.org/10.5066/P95AK9HP
- Homer et al. (2020), NLCD land-cover change: https://doi.org/10.1016/j.isprsjprs.2020.02.019
- ESA Land Cover CCI Product User Guide (2017): http://maps.elie.ucl.ac.be/CCI/viewer/download/ESACCI-LC-Ph2-PUGv2_2.0.pdf
