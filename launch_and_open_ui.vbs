Set objFSO = CreateObject("Scripting.FileSystemObject")
appDir = objFSO.GetParentFolderName(WScript.ScriptFullName)
Set objShell = CreateObject("WScript.Shell")
objShell.CurrentDirectory = appDir
If objFSO.FileExists(appDir & "\FootyNotifier.exe") Then
    objShell.Run """" & appDir & "\FootyNotifier.exe"" --open-ui", 0, False
Else
    objShell.Run """" & appDir & "\.venv\Scripts\pythonw.exe"" -m app.main --open-ui", 0, False
End If
