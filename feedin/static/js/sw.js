const CACHE_NAME = 'feedin-cache-v1';

// Ativa o Service Worker imediatamente
self.addEventListener('install', (event) => {
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(clients.claim());
});

// Responde às requisições
self.addEventListener('fetch', (event) => {
    // 1. Ignora requisições de origens externas ou extensões
    if (!event.request.url.startsWith(self.location.origin)) return;

    // 2. Não intercepta requisições POST, PUT, DELETE (apenas GET)
    if (event.request.method !== 'GET') return;

    const url = new URL(event.request.url);

    // 3. Ignora rotas dinâmicas, painéis, dashboards e requisições do sistema operacional/desenvolvimento
    if (
        url.pathname.includes('/painel/') ||
        url.pathname.includes('/dashboard') ||
        url.pathname.includes('/detalhe_empresa') ||
        url.pathname.includes('__debugger__')
    ) {
        return; // Deixa o navegador lidar diretamente com a rede sem interceptação do SW
    }

    event.respondWith(
        fetch(event.request)
            .then((response) => response)
            .catch(async (err) => {
                // Se a requisição foi abortada pelo próprio navegador (ex: trocou de página/F5),
                // devolve uma resposta neutra sem lançar erro não capturado
                if (err && err.name === 'AbortError') {
                    return new Response('', {
                        status: 499,
                        statusText: 'Client Closed Request'
                    });
                }

                // Tenta buscar do cache se a rede realmente falhou
                const cachedResponse = await caches.match(event.request);
                if (cachedResponse) {
                    return cachedResponse;
                }

                // Se for uma navegação de página (HTML) e falhar totalmente,
                // tenta fallback em cache ('/') ou retorna HTML 503 limpo (sem rejeitar a promise)
                if (event.request.mode === 'navigate') {
                    console.warn('Falha na navegação para:', event.request.url);
                    const homeCached = await caches.match('/');
                    if (homeCached) {
                        return homeCached;
                    }
                    return new Response(
                        '<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><title>Sem conexão</title></head><body style="font-family:sans-serif;padding:2rem;text-align:center;"><h3>Conexão indisponível no momento</h3><p>Verifique sua conexão ou tente recarregar a página em instantes.</p></body></html>',
                        {
                            status: 503,
                            statusText: 'Service Unavailable',
                            headers: { 'Content-Type': 'text/html; charset=utf-8' }
                        }
                    );
                }

                console.log('Modo offline ou lentidão local detectada para:', event.request.url);
                return new Response('Conexão instável detectada.', {
                    status: 503,
                    statusText: 'Service Unavailable',
                    headers: { 'Content-Type': 'text/plain; charset=utf-8' }
                });
            })
    );
});