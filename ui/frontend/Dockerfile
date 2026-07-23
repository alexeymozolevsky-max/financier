# Образ контейнера фронтенда: nginx:alpine раздаёт статический vanilla-JS интерфейс (без сборки).
# Frontend container image: nginx:alpine serving the static vanilla JS interface (no build step).
# תמונת קונטיינר של הפרונטאנד: nginx:alpine המגיש ממשק vanilla JS סטטי (ללא שלב בנייה).
FROM nginx:alpine

# Remove the default nginx site config (replaced by the custom one below)
RUN rm /etc/nginx/conf.d/default.conf

# Install the custom nginx.conf
COPY nginx.conf /etc/nginx/nginx.conf

# Copy static assets into the nginx web root:
#   index.html goes to /usr/share/nginx/html/index.html
#   src/ (including src/styles/, src/vendor/, src/core/, src/ui/) goes to /usr/share/nginx/html/src/
# index.html references assets with root-absolute paths (/src/app.js, /src/styles/tokens.css,
# /src/vendor/lightweight-charts.standalone.production.js), so everything resolves correctly.
COPY index.html /usr/share/nginx/html/index.html
COPY src/       /usr/share/nginx/html/src/

EXPOSE 80
