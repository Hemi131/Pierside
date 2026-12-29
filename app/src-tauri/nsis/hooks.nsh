; Pierside's own engine (own_engine.rs): a WSL distro "pierside-engine" whose disk lives in
; %LOCALAPPDATA%\<identifier>\engine\distro. Uninstalling Pierside (never an update, never a silent
; run) removes it when "Delete the application data" is ticked (that would delete its disk anyway,
; leaving WSL with a distro whose disk is gone), else only when the user says so; default: keep it
; for a later installation.
!macro NSIS_HOOK_PREUNINSTALL
  ; First of all, as Cancel there ends the uninstaller: nothing may be gone by then. (The template asks too, after this
  ; hook.) A running app would also put the PATH entry and the docker context back.
  ${If} $UpdateMode <> 1
    !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
  ${EndIf}
  ; The docker CLI Pierside downloaded for terminals (cli_download.rs), its PATH entry and plugin folder
  ; in ~/.docker/config.json, and the docker context "pierside": the app itself takes them back (the
  ; PATH can be longer than NSIS strings). Never on an update.
  ${If} $UpdateMode <> 1
    nsExec::Exec '"$INSTDIR\${MAINBINARYNAME}.exe" --uninstall-cleanup'
    Pop $R9
  ${EndIf}
  ${If} $UpdateMode <> 1
  ${AndIf} ${FileExists} "$LOCALAPPDATA\${BUNDLEID}\engine\distro\ext4.vhdx"
    StrCpy $R8 0
    ${If} $DeleteAppDataCheckboxState = 1
      StrCpy $R8 1
    ${ElseIfNot} ${Silent}
      MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Also remove Pierside's engine?$\r$\n$\r$\nThis deletes its WSL distro with all its containers, images and volumes, including Pierside's own settings there (SSH engines and their keys, AI access connections). Choose No to keep them for a later installation of Pierside." /SD IDNO IDNO pierside_keep_engine
      StrCpy $R8 1
      pierside_keep_engine:
    ${EndIf}
    ${If} $R8 = 1
      ; The app holds the distro while it runs: close it first (it stops the engine cleanly).
      !insertmacro CheckIfAppIsRunning "$INSTDIR\${MAINBINARYNAME}.exe" "${PRODUCTNAME}"
      ${DisableX64FSRedirection}
      nsExec::Exec '"$SYSDIR\wsl.exe" --unregister pierside-engine'
      Pop $R9
      ${EnableX64FSRedirection}
      ; Unregistering deletes the disk. One still there means that failed: WSL would be left with a distro
      ; whose disk is gone, so nothing of the engine is deleted (nor the folder around it).
      ${If} ${FileExists} "$LOCALAPPDATA\${BUNDLEID}\engine\distro\ext4.vhdx"
        StrCpy $DeleteAppDataCheckboxState 0
        ${IfNot} ${Silent}
          MessageBox MB_OK|MB_ICONEXCLAMATION "Windows couldn't remove Pierside's engine (wsl --unregister, code $R9), so it was left as it is, with its containers and volumes.$\r$\n$\r$\nTo remove it later, run in a terminal: wsl --unregister pierside-engine"
        ${EndIf}
      ${Else}
        RMDir /r "$LOCALAPPDATA\${BUNDLEID}\engine"
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

; The `pierside` command (bin\pierside.exe) on the user's PATH, also on an update: 2.8.0 and older had
; none. The app does it (once per folder: who takes it out keeps it out), as above: the PATH can be
; longer than NSIS strings.
!macro NSIS_HOOK_POSTINSTALL
  nsExec::Exec '"$INSTDIR\${MAINBINARYNAME}.exe" --install-command'
  Pop $R9
!macroend
