// Proxy configuration for development mode
// Forwards API requests to backend services
const { createProxyMiddleware } = require('http-proxy-middleware');

module.exports = function(app) {
  // Proxy settings API to settings service
  app.use(
    '/api/settings',
    createProxyMiddleware({
      target: 'http://settings-dev:4003',
      changeOrigin: true,
    })
  );

  // Proxy predictions management API to settings service (has Docker access)
  app.use(
    '/api/predictions',
    createProxyMiddleware({
      target: 'http://settings-dev:4003',
      changeOrigin: true,
    })
  );

  // Proxy analytics API to analytics service
  app.use(
    '/api',
    createProxyMiddleware({
      target: 'http://elevator-analytics:5000',
      changeOrigin: true,
    })
  );
};
