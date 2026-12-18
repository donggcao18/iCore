# Download the SWE-smith Docker images on Windows

Run these steps in **one PowerShell session from the iCoRe repository root**. The pilot uses 20 images for 60 instances. Pulling the images installs them in Docker Desktop's local cache. This guide stops before running any tests.

If you plan to run extraction on a separate Linux server, download the images there instead. The [Linux runner](README.md) pulls missing images automatically. Your laptop and server have separate Docker caches.

## 1. Check Docker Desktop and disk space

Start Docker Desktop. Open **Settings → Resources → Advanced → Disk image location**. If you want storage on D:, confirm the saved path starts with `D:\` after applying the change and restarting Docker Desktop. Keep the original copy until you have verified your previous images and volumes. [Docker Desktop storage settings](https://docs.docker.com/desktop/settings-and-maintenance/settings/)

```powershell
docker context show
docker info --format '{{.OSType}} {{.Architecture}}'
docker system df
Get-PSDrive -PSProvider FileSystem
```

For a typical Windows x64 laptop, expect `desktop-linux` and `linux x86_64`. If Docker cannot connect, wait for the engine to start. If the context points to a remote host, switch to your local Docker Desktop context before downloading. The pilot images target Linux AMD64.

Sign in to Docker Hub if needed, especially if you encounter a pull rate limit.

```powershell
docker login
```

## 2. Load the pilot's image list

The local pilot manifest contains the exact `image_name` for each instance. You can skip Python and Conda setup if you already have the manifest.

```powershell
$manifest = 'research/diagnostic_path/smith_execution/runs/pilot20.json'
Test-Path -LiteralPath $manifest
```

**Only if this prints False**, generate the manifest. The `runs` directory is excluded from Git. You need the [pinned dataset and its 11 Parquet shards](README.md#1-check-the-host-and-data) for this step.

```powershell
conda activate icore
python -m pip install pyarrow
python -m research.diagnostic_path.smith_execution.inventory `
    --repos 20 --instances-per-repo 3 --selectors-per-instance 2 `
    --output $manifest
```

Read the manifest and check the count before downloading. The first image should be for iniconfig.

```powershell
$cases = (Get-Content -Raw -LiteralPath $manifest | ConvertFrom-Json).cases
$images = @($cases.image_name | Select-Object -Unique)
$images
"$($cases.Count) instances, $($images.Count) images"
if ($images.Count -ne 20) { throw 'Check that you loaded pilot20.json.' }
```

## 3. Download one image first

```powershell
$first = $images[0]
docker pull --platform linux/amd64 $first
if ($LASTEXITCODE -ne 0) { throw "Could not pull $first. Resolve this before continuing." }
docker image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' $first
docker system df
```

Expect `linux/amd64` and a SHA-256 image ID. Check free space on the destination drive before continuing. Image sizes vary and some layers are shared.

## 4. Download the remaining images

This loop pulls one image at a time, skips cached Linux AMD64 images, and continues after individual failures. To resume, rerun this block. In a fresh terminal, first reload the manifest in step 2.

```powershell
$failed = @()
foreach ($image in $images) {
    $platform = docker image inspect --format '{{.Os}}/{{.Architecture}}' $image 2>$null
    if ($LASTEXITCODE -eq 0 -and $platform -eq 'linux/amd64') {
        Write-Host "Cached  $image"
        continue
    }
    Write-Host "Pulling $image"
    docker pull --platform linux/amd64 $image
    if ($LASTEXITCODE -ne 0) { $failed += $image }
}
"Failed downloads: $($failed.Count)"
$failed
```

## 5. Verify all 20 images

```powershell
$missing = @(foreach ($image in $images) {
    $platform = docker image inspect --format '{{.Os}}/{{.Architecture}}' $image 2>$null
    if ($LASTEXITCODE -ne 0 -or $platform -ne 'linux/amd64') { $image }
})
docker system df
if ($missing.Count) {
    $missing
    throw "$($missing.Count) images missing or incompatible. Review the pull errors."
}
"Verified $($images.Count) local Linux AMD64 images."
```

This verifies local image availability. The [single-instance smoke test](README.md#3-smoke-test-the-first-selected-instance) checks the repository branch and test environment. Add `--pull never` to the runner command to use only cached images on the same Docker engine.

### If a pull fails

| Docker message | What to do |
| --- | --- |
| Cannot connect or missing `dockerDesktopLinuxEngine` pipe | Start Docker Desktop, confirm Linux containers are enabled, and retry `docker info`. |
| `toomanyrequests` | Sign in with `docker login` or wait for the limit to reset, then resume step 4. |
| `pull access denied` or `manifest unknown` | Check the exact name and registry access. The pinned dataset may reference an unavailable image. Keep the error and image name for investigation. |
| `no space left on device` | Check the drive and Docker's disk limit before resuming. Avoid deleting volumes or the original disk backup. |

The dataset names omit a tag, so [Docker pull](https://docs.docker.com/reference/cli/docker/image/pull/) defaults to `latest`. The dataset revision alone cannot guarantee identical image contents across machines. The extraction runner records the image ID used for each instance.
