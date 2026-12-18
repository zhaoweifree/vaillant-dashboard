' Silent launcher for Vaillant monitor tray supervisor.
' tray.py self-guards against duplicates via a named mutex.
Option Explicit
Dim fso, shell, here, pyw, bundledPyw, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)

If Not fso.FolderExists(here & "\data") Then fso.CreateFolder here & "\data"

' Priority: VAILLANT_PYW override, bundled runtime, then system pythonw.
pyw = shell.ExpandEnvironmentStrings("%VAILLANT_PYW%")
If pyw = "%VAILLANT_PYW%" Or pyw = "" Then
    bundledPyw = here & "\runtime\python\pythonw.exe"
    If fso.FileExists(bundledPyw) Then
        pyw = bundledPyw
    Else
        pyw = "pythonw"
    End If
End If

shell.CurrentDirectory = here
cmd = """" & pyw & """ """ & here & "\tray.py"""
shell.Run cmd, 0, False
