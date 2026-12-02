Option Explicit

Dim shell, files, scriptDir, folder, marker, lockfile, pyprojectFile, desktopExe
Dim needsSync, uvCheck, result, stream

Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")

scriptDir = files.GetParentFolderName(WScript.ScriptFullName)
folder = files.GetParentFolderName(scriptDir)
shell.CurrentDirectory = folder

On Error Resume Next
uvCheck = shell.Run("cmd.exe /c where uv >nul 2>&1", 0, True)
If Err.Number <> 0 Or uvCheck <> 0 Then
    Err.Clear
    MsgBox "uv is required to run LiveRepoMCP Desktop." & vbCrLf & vbCrLf & _
           "Install uv from:" & vbCrLf & _
           "https://docs.astral.sh/uv/getting-started/installation/", _
           vbExclamation, "LiveRepoMCP Desktop"
    WScript.Quit 1
End If
On Error GoTo 0

marker = folder & "\.venv\.live-repo-ready"
lockfile = folder & "\uv.lock"
pyprojectFile = folder & "\pyproject.toml"
desktopExe = folder & "\.venv\Scripts\live-repo-desktop.exe"

needsSync = Not files.FileExists(marker) Or Not files.FileExists(desktopExe)
If Not needsSync Then
    If Not files.FileExists(lockfile) Or Not files.FileExists(pyprojectFile) Then
        needsSync = True
    ElseIf files.GetFile(lockfile).DateLastModified > files.GetFile(marker).DateLastModified Or _
           files.GetFile(pyprojectFile).DateLastModified > files.GetFile(marker).DateLastModified Then
        needsSync = True
    End If
End If

On Error Resume Next
If needsSync Then
    result = shell.Run("cmd.exe /c title LiveRepoMCP Setup && uv sync", 1, True)
    If Err.Number <> 0 Or result <> 0 Then
        Err.Clear
        MsgBox "LiveRepoMCP setup failed. Check that uv is installed and try again, or run 'uv sync' in a terminal.", vbExclamation, "LiveRepoMCP Desktop"
        WScript.Quit 1
    End If
    Set stream = files.CreateTextFile(marker, True)
    stream.Close
    If Err.Number <> 0 Then
        Err.Clear
        MsgBox "Could not save setup status. Please try again.", vbExclamation, "LiveRepoMCP Desktop"
        WScript.Quit 1
    End If
End If

result = shell.Run("uv run --no-sync live-repo-desktop", 0, True)
If Err.Number <> 0 Or result <> 0 Then
    Err.Clear
    MsgBox "LiveRepoMCP Desktop could not start. Run 'uv run live-repo-desktop' in a terminal for details.", vbExclamation, "LiveRepoMCP Desktop"
    WScript.Quit 1
End If
