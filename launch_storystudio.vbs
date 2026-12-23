' StoryStudio launcher: starts the server if not running, then opens the browser.
Option Explicit

Dim sh, url, up
Set sh = CreateObject("MSXML2.XMLHTTP")
url = "http://127.0.0.1:5200/api/status"
up = False

On Error Resume Next
sh.open "GET", url, False
sh.send
If Err.Number = 0 And sh.status = 200 Then up = True
On Error GoTo 0

If Not up Then
  Dim wsh
  Set wsh = CreateObject("WScript.Shell")
  wsh.CurrentDirectory = "C:\Projects\StoryStudio"
  wsh.Run "pythonw server.py", 0, False
  WScript.Sleep 1500
End If

CreateObject("WScript.Shell").Run "http://127.0.0.1:5200/", 1, False
