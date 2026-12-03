@echo off
rem Loads the plugin in QGIS with a temporary profile, runs it and saves screenshots to docs\.
rem   scripts\gui_check.bat [OSGeo4W root] [lasR extdata folder]
setlocal
set "O4W=%~1"
if "%O4W%"=="" set "O4W=%OSGEO4W_ROOT%"
set "ALS_EXTDATA=%~2"
if "%ALS_EXTDATA%"=="" set "ALS_EXTDATA=%~dp0..\..\pylasr-windows-wheels\lasR\inst\extdata"
set "ALS_REPO=%~dp0.."
set "TMPROOT=%TEMP%\als_trees_gui_%RANDOM%"
set "ALS_OUT=%TMPROOT%\out"
set "ALS_LOG=%TMPROOT%\gui_check.log"
mkdir "%TMPROOT%\profiles"
set "LAUNCHER=%O4W%\bin\qgis-ltr.bat"
if not exist "%LAUNCHER%" set "LAUNCHER=%O4W%\bin\qgis.bat"
call "%LAUNCHER%" --profiles-path "%TMPROOT%\profiles" --nologo --noplugins --code "%~dp0gui_check.py"
rem qgis*.bat starts QGIS detached: wait for the log
for /l %%i in (1,1,300) do (
  findstr /b "EXIT" "%ALS_LOG%" >nul 2>&1 && goto done
  ping -n 3 127.0.0.1 >nul
)
echo Timeout waiting for QGIS
exit /b 1
:done
ping -n 4 127.0.0.1 >nul
type "%ALS_LOG%"
findstr /b /c:"EXIT 0" "%ALS_LOG%" >nul
set RESULT=%ERRORLEVEL%
rmdir /s /q "%TMPROOT%" 2>nul
exit /b %RESULT%
