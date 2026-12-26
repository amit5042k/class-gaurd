# PyInstaller build spec:  pyinstaller classguard.spec
# Produces dist/ClassGuard/ (a folder app).
import os

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

block_cipher = None

datas = [("app/assets/icon.png", "app/assets"), ("app/assets/icon.ico", "app/assets"),
         ("app/assets/hevc_sample.mp4", "app/assets"),
         ("app/lang", "app/lang"),                             # Hindi and Punjabi
         ("app/assets/models", "app/assets/models"),            # mood networks + licences
         ("app/web/page", "app/web/page")]                      # the phone page
hiddenimports = ["app.ui.pages.users", "sqlalchemy.dialects.sqlite"]

datas += collect_data_files("cv2", includes=["data/*.xml"])      # Haar face detector
# The ONVIF descriptions lie next to the package, in site-packages/wsdl. Without them no
# PTZ camera of UNV or another ONVIF brand could be moved in the installed program.
import onvif
datas += [(os.path.join(os.path.dirname(os.path.dirname(onvif.__file__)), "wsdl"), "wsdl")]
for optional in ("face_recognition_models",):
    try:
        datas += collect_data_files(optional)
        hiddenimports += collect_submodules(optional)
    except Exception:
        pass
hiddenimports += ["face_recognition", "dlib", "wsdiscovery", "zeep"]
try:
    hiddenimports += collect_submodules("av")  # alternative (H.265) decoder
except Exception:
    pass

excludes = ["tkinter", "matplotlib", "IPython", "pytest", "skimage", "scipy",
            "tensorflow", "keras", "tf_keras", "deepface", "torch"]

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    cipher=block_cipher,
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ClassGuard",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon="app/assets/icon.ico",
)
coll = COLLECT(exe, a.binaries, a.zipfiles, a.datas, strip=False, upx=False, name="ClassGuard")
