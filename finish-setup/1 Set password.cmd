@echo off
rem Sets the pc-waker login password on the Pi (you type it twice, min 12 chars), then restarts the service.
ssh -t pi "cd ~/pc-waker && python3 server.py set-password && sudo systemctl restart pc-waker && systemctl is-active pc-waker"
pause
