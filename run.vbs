' Запуск без чёрного окна консоли.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir

On Error Resume Next
sh.Run "pythonw """ & dir & "\chat_server.py""", 0, False
If Err.Number <> 0 Then
  Err.Clear
  sh.Run "cmd /c python """ & dir & "\chat_server.py""", 0, False
End If
