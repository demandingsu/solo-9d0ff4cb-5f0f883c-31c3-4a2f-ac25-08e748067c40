FROM python:3.12-slim

WORKDIR /srv/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000
# 两个工作进程共用同一个 SQLite 文件：跨进程串行由数据库写事务
# （BEGIN IMMEDIATE）保证，而非进程内锁
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
