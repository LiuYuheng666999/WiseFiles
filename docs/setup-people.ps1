param([string]$DataDirectory = $(if ($env:WISEFILES_HOME) { $env:WISEFILES_HOME } else { Join-Path $env:LOCALAPPDATA 'WiseFiles' }))

$ErrorActionPreference = 'Stop'
$people = Join-Path $DataDirectory 'PeopleModels'
$runtime = Join-Path $people 'runtime'
$models = Join-Path $people 'models'
$revision = '48b10fa505aeb51fbd127fc60a5c660040e823b7'
$baseUrl = "https://media.githubusercontent.com/media/opencv/opencv_zoo/$revision/models"
$entries = @(
    @{ Folder='face_detection_yunet'; File='face_detection_yunet_2023mar.onnx';
       Sha='8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4' },
    @{ Folder='face_recognition_sface'; File='face_recognition_sface_2021dec.onnx';
       Sha='0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79' }
)
New-Item -ItemType Directory -Path $models -Force | Out-Null
$python = Join-Path $runtime 'Scripts/python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
    py -3.12 -m venv $runtime
    if ($LASTEXITCODE) { throw 'Python 3.12 virtual environment setup failed. Install trusted Python 3.12 x64 first.' }
}
& $python -I -m pip --disable-pip-version-check install --only-binary=:all: --index-url https://pypi.org/simple 'opencv-python-headless==4.13.0.92' 'numpy==2.2.6'
if ($LASTEXITCODE) { throw 'OpenCV installation failed; check your network and Python version.' }
foreach ($model in $entries) {
    $target = Join-Path $models $model.File
    if (Test-Path -LiteralPath $target -PathType Leaf) {
        if ((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $model.Sha) {
            throw "Existing file failed hash verification and was not overwritten: $target"
        }
        continue
    }
    $staged = Join-Path $models ($model.File + '.' + [Guid]::NewGuid().ToString('N') + '.tmp')
    try {
        Invoke-WebRequest -UseBasicParsing -Uri "$baseUrl/$($model.Folder)/$($model.File)" -OutFile $staged
        if ((Get-FileHash -LiteralPath $staged -Algorithm SHA256).Hash -ne $model.Sha) {
            throw 'Downloaded model failed hash verification.'
        }
        Move-Item -LiteralPath $staged -Destination $target
    } finally {
        if (Test-Path -LiteralPath $staged -PathType Leaf) { Remove-Item -LiteralPath $staged }
    }
}
& $python -I -c "import cv2; assert hasattr(cv2, 'FaceDetectorYN') and hasattr(cv2, 'FaceRecognizerSF'); print(cv2.__version__)"
if ($LASTEXITCODE) { throw 'OpenCV face model API validation failed.' }
Write-Host 'People album components ready. No photos were read.'
