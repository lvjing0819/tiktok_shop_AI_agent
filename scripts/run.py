"""Start the local API and worker together; Ctrl-C shuts down both."""
import subprocess
import sys
import time
import os


def main():
    port=os.getenv('API_PORT','8000')
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise SystemExit('API_PORT必须是1到65535之间的端口号')
    children=[]
    try:
        for args in [('app.worker',), ('uvicorn','app.main:app','--host','127.0.0.1','--port',port)]:
            children.append(subprocess.Popen([sys.executable,'-m',*args]))
        print(f'工作台地址：http://127.0.0.1:{port}', flush=True)
        while all(child.poll() is None for child in children):
            time.sleep(.5)
        raise SystemExit('一个服务已退出，请检查上方日志')
    except KeyboardInterrupt:
        pass
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__=='__main__':
    main()
