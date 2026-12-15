# kordoc 엔진(기본). 버전 고정 — 출력이 버전을 탄다.
FROM node:22-slim AS kordoc
RUN npm i -g kordoc@4.25.57

FROM python:3.12-slim

# docling 런타임(opencv)에 필요한 최소 라이브러리
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Docling 레이아웃/TableFormer 모델을 빌드 타임에 받아 상주(런타임 다운로드 회피)
RUN python -c "from docling.utils.model_downloader import download_models; download_models()"
# 위에서 받은 모델을 실제로 쓰게 한다. 이 경로를 안 주면 docling은 받아 둔 걸 두고
# 첫 변환 때 Hugging Face Hub에서 다시 받는다(실측) — 워커는 네트워크 없이 돈다.
ENV DOCLING_ARTIFACTS_PATH=/root/.cache/docling/models HF_HUB_OFFLINE=1

COPY --from=kordoc /usr/local/bin/node /usr/local/bin/node
COPY --from=kordoc /usr/local/lib/node_modules/kordoc /usr/local/lib/node_modules/kordoc
RUN ln -s ../lib/node_modules/kordoc/dist/cli.js /usr/local/bin/kordoc

COPY app/ app/
COPY static/ static/

ENV PDF2MD_DATA=/data
EXPOSE 8001
CMD ["uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8001"]
