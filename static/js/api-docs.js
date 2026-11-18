// The /docs and /redoc pages. The pages themselves are public shells; the
// schema is not, and a browser's address bar cannot send a login. So this
// fetches /openapi.json with whatever the main page signed in with (its
// session token, or a legacy single-user API key) and hands the viewer the
// schema itself. Swagger's "Try it out" requests carry the same credentials.
(function () {
    'use strict';

    const mount = document.getElementById('api-docs');
    const { viewer, openapi, home } = mount.dataset;

    function credentials() {
        const headers = {};
        try {
            const token = localStorage.getItem('sessionToken');
            const apiKey = localStorage.getItem('apiKey');
            if (token) headers['Authorization'] = `Bearer ${token}`;
            else if (apiKey) headers['X-API-Key'] = apiKey;
        } catch (e) {
            // Storage blocked: carry on without, and an open install still works.
        }
        return headers;
    }

    function explain(message) {
        mount.replaceChildren();
        mount.style.cssText = 'font-family: system-ui, sans-serif; max-width: 40rem; margin: 4rem auto; padding: 0 1rem; line-height: 1.5;';
        const heading = document.createElement('h1');
        heading.textContent = 'Music Grabber - API';
        const text = document.createElement('p');
        text.textContent = message + ' ';
        const link = document.createElement('a');
        link.href = home;
        link.textContent = 'Open Music Grabber';
        text.appendChild(link);
        mount.append(heading, text);
    }

    function show(spec) {
        if (viewer === 'redoc') {
            Redoc.init(spec, {}, mount);
            return;
        }
        SwaggerUIBundle({
            spec,
            domNode: mount,
            layout: 'BaseLayout',
            deepLinking: true,
            showExtensions: true,
            showCommonExtensions: true,
            presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
            requestInterceptor: (request) => {
                Object.assign(request.headers, credentials());
                return request;
            },
        });
    }

    fetch(openapi, { headers: credentials() })
        .then((response) => {
            if (response.status === 401) {
                explain('This install needs a login. Sign in to Music Grabber in this browser, then come back to this page.');
                return null;
            }
            if (response.status === 403) {
                explain('This account has to change its password first.');
                return null;
            }
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.json();
        })
        .then((spec) => { if (spec) show(spec); })
        .catch((error) => explain(`The API schema could not be loaded (${error.message}).`));
})();
