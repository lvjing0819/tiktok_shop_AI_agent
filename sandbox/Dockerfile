FROM python:3.12-slim
LABEL ai.tiktok.shop.sandbox="v8"
COPY --chmod=0444 worker.py command_policy.py timeout_policy.py /opt/shop-sandbox/
RUN python -c "import os; assert all(os.access('/usr/bin/'+n, os.X_OK) for n in ('cat','head','tail','wc'))"
USER 65532:65532
WORKDIR /work
ENTRYPOINT ["python", "-I", "-B", "/opt/shop-sandbox/worker.py"]
