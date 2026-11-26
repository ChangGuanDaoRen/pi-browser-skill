Option Explicit
' Edge debug browser (browser-agent) - one-click launcher (CDP 9225, PAC 8767).
' Pure ASCII on purpose: wscript decodes .vbs as ANSI; Chinese would garble.
' All real work lives in debug_browser.py launch (same folder):
'   optional login-state import -> serve proxy.pac over local HTTP (foreign
'   sites -> browser-go unified port 127.0.0.1:17890, direct failover) ->
'   start ./profile with CDP -> wait -> write a doctor summary to start.log.
' It NEVER kills any process. If 9225 is busy with a non-CDP process, close
' the old debug browser by hand and double-click this file again.
Dim sh, fso, here, py, helper, q, rc
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
q = Chr(34)
py = FindPython("python.exe", here)
If py = "" Then
    MsgBox "python.exe not found (PATH and this folder). Install Python 3 and add it to PATH.", 16, "Edge debug browser (browser-agent)"
    WScript.Quit 2
End If
helper = here & "\debug_browser.py"

Function Quote(s)
    Quote = q & s & q
End Function

rc = sh.Run(Quote(py) & " " & Quote(helper) & " launch", 0, True)
If rc <> 0 Then
    MsgBox "Launch / doctor FAILED (exit " & rc & "). See start.log in this folder.", 16, "Edge debug browser (browser-agent)"
    WScript.Quit rc
End If
WScript.Quit 0

' Locate python without hard-coded drive letters: this folder -> PATH -> py launcher.
Function FindPython(name, base)
    Dim ex, txt, lines, line, sysroot
    FindPython = ""
    If fso.FileExists(base & "\" & name) Then
        FindPython = base & "\" & name
        Exit Function
    End If
    On Error Resume Next
    txt = ""
    Set ex = sh.Exec(sh.ExpandEnvironmentStrings("%ComSpec%") & " /c where " & name)
    If Err.Number = 0 Then txt = ex.StdOut.ReadAll()
    If Err.Number <> 0 Then txt = ""
    Err.Clear
    On Error GoTo 0
    If Len(txt) > 0 Then
        For Each line In Split(txt, vbCrLf)
            line = Trim(line)
            If Len(line) > 0 Then
                If fso.FileExists(line) Then
                    FindPython = line
                    Exit Function
                End If
            End If
        Next
    End If
    If FindPython = "" Then
        sysroot = sh.ExpandEnvironmentStrings("%SystemRoot%")
        If fso.FileExists(sysroot & "\py.exe") Then FindPython = sysroot & "\py.exe"
    End If
End Function
