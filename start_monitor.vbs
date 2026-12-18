' Silent launcher for Vaillant monitor tray supervisor.
' tray.py self-guards against duplicates via a named mutex.
Option Explicit
Dim fso, shell, here, pyw, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
here = fso.GetParentFolderName(WScript.ScriptFullName)

If Not fso.FolderExists(here & "\data") Then fso.CreateFolder here & "\data"

' Override with VAILLANT_PYW environment variable when needed.
pyw = shell.ExpandEnvironmentStrings("%VAILLANT_PYW%")
If pyw = "%VAILLANT_PYW%" Or pyw = "" Then pyw = "pythonw"

shell.CurrentDirectory = here
cmd = """" & pyw & """ """ & here & "\tray.py"""
shell.Run cmd, 0, False
