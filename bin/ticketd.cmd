@echo off
rem Windows entry for cmd / PowerShell (Git Bash uses bin/ticketd). Interpreter: TICKETD_PYTHON, else py -3.
rem realpath: in a managed install %~dp0.. goes through the current junction; pin the real version dir so modules
rem imported later still come from this version even if current is switched meanwhile.
rem Kept ASCII (cmd reads .cmd files in the OEM code page); goto instead of an if-block so a ) in the arguments can't end the block.
rem Run and exit on one line: cmd re-reads this file after each line, and `ticket update adopt --undo` deletes it
rem (the current junction goes away) - a second line would fail with "cannot find the path" and exit 1.
setlocal
if not defined TICKETD_PYTHON goto pylauncher
"%TICKETD_PYTHON%" -c "import os, sys; sys.path.insert(0, os.path.realpath(sys.argv.pop(1))); from ticketd.daemon import main; sys.exit(main())" "%~dp0.." %* & exit /b
:pylauncher
py -3 -c "import os, sys; sys.path.insert(0, os.path.realpath(sys.argv.pop(1))); from ticketd.daemon import main; sys.exit(main())" "%~dp0.." %* & exit /b
