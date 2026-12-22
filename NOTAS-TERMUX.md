# Instalación de Notas en Termux

```bash
pkg update -y
pkg install -y python git python-lxml python-pillow
cd ~/notas-estudiantes
python -m pip install --user --no-deps Flask==3.1.1 reportlab==4.4.2 python-docx==1.1.2 openpyxl==3.1.5
python -m pip install --user blinker click itsdangerous jinja2 markupsafe werkzeug charset-normalizer
mkdir -p data/uploads
```

Para ejecutar:

```bash
notas
```

La aplicación queda disponible en `http://127.0.0.1:5000`.

## Alias recomendados

Agrega el contenido de `termux/notas-aliases.sh` a `~/.zshrc` o `~/.bashrc`, y ejecuta `source ~/.zshrc` (o `source ~/.bashrc`).

## Prompt para otra IA

Instala esta aplicación Flask en Termux ARM64. Instala primero las extensiones nativas con `pkg` (`python-lxml` y `python-pillow`). Instala Flask, ReportLab, python-docx y openpyxl con `pip --user --no-deps`, seguido de las dependencias puramente Python. No compiles lxml desde código fuente. Crea `data/uploads`, inicia `python app.py` en segundo plano con salida en `notas.log`, verifica el proceso y el puerto 5000, y corrige cualquier error leyendo ese log.
