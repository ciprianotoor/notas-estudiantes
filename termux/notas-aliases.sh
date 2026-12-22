# Alias para Notas en Termux (Zsh y Bash)
notas() {
  cd "$HOME/notas-estudiantes" || return 1
  if pgrep -f '[p]ython app.py' >/dev/null 2>&1; then
    echo "Notas ya está ejecutándose en http://127.0.0.1:5000"
    return 0
  fi
  mkdir -p data/uploads
  nohup python app.py > notas.log 2>&1 &
  echo "Notas iniciada en http://127.0.0.1:5000"
}

notas-update() {
  cd "$HOME/notas-estudiantes" || return 1
  git pull --ff-only || return 1
  pkg install -y python-lxml python-pillow || return 1
  python -m pip install --user --no-deps Flask==3.1.1 reportlab==4.4.2 python-docx==1.1.2 openpyxl==3.1.5 || return 1
  python -m pip install --user blinker click itsdangerous jinja2 markupsafe werkzeug charset-normalizer || return 1
  mkdir -p data/uploads
  notas-stop
  notas
}

notas-stop() {
  pkill -f '[p]ython app.py' 2>/dev/null || true
  echo "Notas detenida"
}

notas-log() {
  tail -f "$HOME/notas-estudiantes/notas.log"
}

notas-status() {
  if pgrep -f '[p]ython app.py' >/dev/null 2>&1; then
    echo 'Notas activa en http://127.0.0.1:5000'
  else
    echo 'Notas detenida'
  fi
}
