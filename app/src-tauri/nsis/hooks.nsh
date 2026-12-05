; Pierside's own engine (own_engine.rs): a WSL distro "pierside-engine" whose disk lives in
; %LOCALAPPDATA%\<identifier>\engine\distro. Uninstalling Pierside (never an update, never a silent
; run) removes it when "Delete the application data" is ticked (that would delete its disk anyway,
; leaving WSL with a distro whose disk is gone), else only when the user says so; default: keep it
; for a later installation.
!macro NSIS_HOOK_PREUNINSTALL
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
      RMDir /r "$LOCALAPPDATA\${BUNDLEID}\engine"
    ${EndIf}
  ${EndIf}
!macroend
