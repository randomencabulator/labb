# The app's server: backend/, TypeScript run by Node on port 8080. It's built from the app's folder so
# it can copy db/, but it's only the server: the page (frontend/) is built and served apart, by itself.
# Packages go in backend/package.json, with exact versions: dependencies for what runs, devDependencies
# for types.
FROM node:24-alpine
WORKDIR /app
COPY backend/package.json ./
RUN npm install --no-audit --no-fund --loglevel=error
COPY backend/ ./
COPY db/ ./db/
# The types are checked here, so a mistake fails the build with its file and line; Node then runs the
# .ts files as they are (it leaves out the types), so there's nothing compiled
RUN npx tsc && npm prune --omit=dev --no-audit --no-fund --loglevel=error
ENV NODE_ENV=production
EXPOSE 8080
CMD ["node", "--disable-warning=ExperimentalWarning", "server.ts"]
