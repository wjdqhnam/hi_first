# 관리 웹 실행: python run_web.py → http://localhost:8100
import uvicorn

if __name__ == "__main__":
    uvicorn.run("web.admin_server:app", host="127.0.0.1", port=8100)
