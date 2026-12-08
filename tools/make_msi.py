"""Author a per-user package using the Windows Installer bindings supplied by CPython 3.12."""
from pathlib import Path
import msilib as msi
from msilib import schema, sequence
import sys
from uuid import UUID, uuid5

NAMESPACE = UUID("ad9b9c0c-7dc0-47fe-a7e1-fd020c961c41")


def guid(name):
    return "{" + str(uuid5(NAMESPACE, name)).upper() + "}"


def build(stage, output, version):
    db = msi.init_database(str(output), schema, "ZXO ModelRelay", guid("version:" + version), version, "ZXO")
    info = db.GetSummaryInformation(5)
    info.SetProperty(msi.PID_WORDCOUNT, 10)  # Compressed, long names, installs without elevation
    info.SetProperty(msi.PID_PAGECOUNT, 500)
    info.Persist()
    # Related-product detection and the OS registry lookup must precede LaunchConditions.
    early_actions = {"FindRelatedProducts", "AppSearch", "LaunchConditions", "RemoveExistingProducts"}
    for table in sequence.tables:
        rows = getattr(sequence, table)
        if table in ("InstallUISequence", "InstallExecuteSequence"):
            rows = [row for row in rows if row[0] not in early_actions]
        msi.add_data(db, table, rows)
    msi.add_data(db, "Property", [
        ("UpgradeCode", "{" + str(NAMESPACE).upper() + "}"), ("ARPPRODUCTICON", "ModelRelay.ico"),
        ("INSTALLLEVEL", "1"), ("SecureCustomProperties", "PREVIOUS;NEWER"),
    ])
    # Handle future major upgrades within the current user's installation context.
    msi.add_data(db, "Upgrade", [
        ("{" + str(NAMESPACE).upper() + "}", None, version, None, 1, None, "PREVIOUS"),
        ("{" + str(NAMESPACE).upper() + "}", version, None, None, 2, None, "NEWER"),
    ])
    # MSI's VersionNT64 and WindowsBuild values stop at 603/9600 on modern Windows.
    msi.add_data(db, "RegLocator", [("OSBuild", 2, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion",
                                    "CurrentBuildNumber", 18)])
    msi.add_data(db, "AppSearch", [("REALWINDOWSBUILD", "OSBuild")])
    msi.add_data(db, "LaunchCondition", [
        ("NOT NEWER", "A newer version of ZXO ModelRelay is already installed."),
        ("Installed OR (VersionNT64 AND REALWINDOWSBUILD >= 10240)", "ZXO ModelRelay requires Windows 10 or newer (64-bit)."),
    ])
    for table in ("InstallUISequence", "InstallExecuteSequence"):
        actions = [("FindRelatedProducts", None, 25), ("AppSearch", None, 50), ("LaunchConditions", None, 100)]
        if table == "InstallExecuteSequence":
            actions.append(("RemoveExistingProducts", "PREVIOUS", 1510))
        msi.add_data(db, table, actions)
    msi.add_data(db, "Directory", [
        ("TARGETDIR", None, "SourceDir"), ("LocalAppDataFolder", "TARGETDIR", "."),
        ("PersonalPrograms", "LocalAppDataFolder", "Programs"), ("ZXOPrograms", "PersonalPrograms", "ZXO"),
        ("INSTALLDIR", "ZXOPrograms", "MODELREL|ModelRelay"), ("RuntimeFolder", "INSTALLDIR", "runtime"),
        ("DesktopFolder", "TARGETDIR", "."), ("ProgramMenuFolder", "TARGETDIR", "."),
    ])
    msi.add_data(db, "Feature", [("DesktopApp", None, "ModelRelay", "Windows model router", 1, 1, "INSTALLDIR", 0)])
    cab = msi.CAB("ModelRelay.cab")
    ids = {}
    for i, file in enumerate(sorted(p for p in stage.rglob("*") if p.is_file()), 1):
        rel = file.relative_to(stage).as_posix()
        directory = "INSTALLDIR" if file.parent == stage else "RuntimeFolder"
        component, key, file_id = f"C{i}", f"Registry{i}", f"F{i}"
        ids[rel] = (component, file_id)
        msi.add_data(db, "Component", [(component, guid("component:" + rel), directory, 4, None, key)])
        msi.add_data(db, "Registry", [(key, 1, r"Software\ZXO\ModelRelay\Components", rel, "[ProductVersion]", component)])
        msi.add_data(db, "FeatureComponents", [("DesktopApp", component)])
        ordinal, _ = cab.append(str(file), file.name, file_id)
        short_name = f"F{i:06d}" + ("." + file.suffix[1:4].upper() if file.suffix else "")
        msi.add_data(db, "File", [(file_id, component, f"{short_name}|{file.name}", file.stat().st_size,
                                   None, None, 512, ordinal)])
    owner, app_id = ids["ModelRelay.pyz"]
    pythonw = ids["runtime/pythonw.exe"][1]
    msi.add_data(db, "Icon", [("ModelRelay.ico", msi.Binary(str(stage / "ModelRelay.ico")))])
    msi.add_data(db, "Shortcut", [
        (key, folder, "MODELREL|ZXO ModelRelay", owner, f"[#{pythonw}]", f'"[#{app_id}]"',
         "ModelRelay", None, "ModelRelay.ico", 0, 1, "INSTALLDIR")
        for key, folder in (("DesktopIcon", "DesktopFolder"), ("StartMenuIcon", "ProgramMenuFolder"))
    ])
    msi.add_data(db, "RemoveFile", [(f"Remove{i}", owner, None, d, 2)
                 for i, d in enumerate(("RuntimeFolder", "INSTALLDIR", "ZXOPrograms"))])
    cab.commit(db)
    db.Commit()


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
