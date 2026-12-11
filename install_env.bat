@echo off
chcp 936 >nul
cd /d "%~dp0"
set PYTHONPATH=
set PIP_DISABLE_PIP_VERSION_CHECK=1

echo [1/5] »ù´¡ÒÀÀµ
venv\Scripts\python.exe -m pip install --no-input numpy==2.2.6 pandas==2.3.3 Pillow==12.3.0 pillow-heif==1.8.1 opencv-python-headless tqdm==4.70.1 requests==2.34.2 scikit-learn==1.7.2 scipy==1.15.3 reverse_geocoder==1.5.1

echo [2/5] streamlit
venv\Scripts\python.exe -m pip install --no-input streamlit==1.65.0

echo [3/5] transformers
venv\Scripts\python.exe -m pip install --no-input transformers==4.46.3 tokenizers==0.20.3 huggingface-hub==0.26.5 safetensors sentencepiece

echo [4/5] torch CUDA12.4
venv\Scripts\python.exe -m pip install --no-input torch==2.6.0+cu124 torchvision==0.21.0+cu124 --index-url https://download.pytorch.org/whl/cu124

echo [5/5] facenet-pytorch
venv\Scripts\python.exe -m pip install --no-input --no-deps facenet-pytorch==2.6.0

echo ==== INSTALL DONE ====
venv\Scripts\python.exe -c "import numpy,pandas,torch,cv2,streamlit;print('torch',torch.__version__,'cuda',torch.cuda.is_available())"
