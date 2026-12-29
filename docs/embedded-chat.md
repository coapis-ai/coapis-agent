# CoApis Embedded Chat Integration Guide

## Overview

CoApis supports integrating AI chat into external systems via **iframe embedding** or a **JavaScript SDK**.

### Features

- ✅ Optional scene (with scene / without scene)
- ✅ Token authentication
- ✅ postMessage two-way communication
- ✅ Draggable, resizable floating window
- ✅ Event callbacks

---

## Method 1: iframe Embedding

The simplest integration method, suitable for any system that supports iframes.

### Basic Usage

```html
<!-- No scene: default AI assistant -->
<iframe 
  src="https://your-coapis.com/chat/embedded?token=YOUR_TOKEN" 
  width="800" 
  height="600"
  style="border: none; border-radius: 8px;"
/>

<!-- With scene: scene agent -->
<iframe 
  src="https://your-coapis.com/chat/embedded?token=YOUR_TOKEN&scene_id=meeting-minutes&scene_name=会议纪要" 
  width="800" 
  height="600"
  style="border: none; border-radius: 8px;"
/>
```

> Note: the sample URL keeps `scene_name=会议纪要` verbatim (`会议纪要` = "Meeting Minutes"); replace it with your own scene name.

### URL Parameters

| Parameter | Required | Description |
|------|------|------|
| `token` | ✅ | Authentication token |
| `scene_id` | ❌ | Scene ID (the default agent is used if omitted) |
| `scene_name` | ❌ | Scene name (used for display) |

### postMessage Communication

After the iframe loads, you can communicate with it via postMessage.

#### Inbound Messages (external system → CoApis)

```javascript
const iframe = document.querySelector('iframe');

// Send a message
iframe.contentWindow.postMessage({
  type: 'COAPIS_SEND_MESSAGE',
  payload: { message: 'Hello' }
}, '*');

// Get state
iframe.contentWindow.postMessage({
  type: 'COAPIS_GET_STATE'
}, '*');
```

#### Outbound Events (CoApis → external system)

```javascript
window.addEventListener('message', (event) => {
  const { type, data } = event.data;
  
  switch (type) {
    case 'COAPIS_READY':
      console.log('Chat page is ready');
      break;
      
    case 'COAPIS_MESSAGE_RECEIVED':
      console.log('AI reply:', data.message);
      break;
      
    case 'COAPIS_MESSAGE_SENT':
      console.log('User message sent:', data.message);
      break;
      
    case 'COAPIS_ERROR':
      console.error('Error:', data.error);
      break;
      
    case 'COAPIS_STATE_CHANGE':
      console.log('State change:', data.state);
      break;
  }
});
```

---

## Method 2: JavaScript SDK

Provides a friendlier API that encapsulates iframe creation and communication logic.

### Loading the SDK

```html
<script src="https://your-coapis.com/sdk/coapis-chat.js"></script>
```

### Usage Examples

#### 1. Floating Window Mode

```javascript
// Open the floating chat window
const chat = CoApisChat.open({
  baseUrl: 'https://your-coapis.com',
  token: 'YOUR_TOKEN',
  sceneId: 'meeting-minutes',  // optional
  sceneName: 'Meeting Minutes', // optional
  width: 700,
  height: 500,
  onReady: () => console.log('Chat is ready'),
  onMessage: (msg) => console.log('AI reply:', msg),
  onError: (err) => console.error('Error:', err),
  onClose: () => console.log('Window closed'),
});

// Send a message
chat.sendMessage('Hello');

// Close the window
chat.close();

// Destroy the instance
chat.destroy();
```

#### 2. Container Embedding Mode

```html
<div id="chat-container" style="width: 800px; height: 600px;"></div>

<script>
const chat = CoApisChat.init({
  baseUrl: 'https://your-coapis.com',
  token: 'YOUR_TOKEN',
  container: document.getElementById('chat-container'),
  sceneId: 'meeting-minutes',  // optional
  onMessage: (msg) => console.log('AI reply:', msg),
});
</script>
```

### API Reference

#### `CoApisChat.init(config)`

Initializes the chat window.

| Parameter | Type | Required | Description |
|------|------|------|------|
| `baseUrl` | string | ✅ | CoApis service address |
| `token` | string | ✅ | Authentication token |
| `sceneId` | string | ❌ | Scene ID |
| `sceneName` | string | ❌ | Scene name |
| `container` | HTMLElement | ❌ | Container element (a floating window is created if omitted) |
| `width` | number/string | ❌ | Width (default 700px) |
| `height` | number/string | ❌ | Height (default 500px) |
| `position` | { x, y } | ❌ | Floating window position |
| `draggable` | boolean | ❌ | Whether the window is draggable (default true) |
| `resizable` | boolean | ❌ | Whether the window is resizable (default true) |
| `theme` | 'light' \| 'dark' | ❌ | Theme (default light) |
| `onReady` | function | ❌ | Ready callback |
| `onMessage` | function | ❌ | Message-received callback |
| `onMessageSent` | function | ❌ | Message-sent callback |
| `onError` | function | ❌ | Error callback |
| `onClose` | function | ❌ | Close callback |

#### `CoApisChat.open(options)`

Quickly opens a floating chat window (simplified API).

#### Instance Methods

| Method | Description |
|------|------|
| `sendMessage(message)` | Send a message |
| `getState()` | Get state |
| `close()` | Close the window |
| `destroy()` | Destroy the instance |

---

## Obtaining a Token

### Method 1: Get It After Logging In

After the user logs in, get the token from the browser developer tools:

1. Open browser developer tools (F12)
2. Switch to the Application tab
3. Find Local Storage → your-coapis.com
4. Copy the value of `auth_token`

### Method 2: Get It via API

```bash
curl -X POST https://your-coapis.com/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username": "your-username", "password": "your-password"}'
```

Response:
```json
{
  "token": "eyJhbGciOiJIUzI1NiIs...",
  "user": { ... }
}
```

---

## Security Notes

1. **Token protection**: The token is sensitive information; do not hard-code it in client-side code
2. **HTTPS**: Production environments must use HTTPS
3. **Token expiry**: Tokens expire; handle expiry by re-acquiring a new token
4. **Cross-origin**: Make sure the CoApis server is configured with correct CORS

---

## Sample Code

### Complete Example: Floating Chat Window

```html
<!DOCTYPE html>
<html>
<head>
  <title>CoApis Chat Demo</title>
</head>
<body>
  <h1>My App</h1>
  <button id="open-chat">Open Chat</button>

  <script src="https://your-coapis.com/sdk/coapis-chat.js"></script>
  <script>
    const openBtn = document.getElementById('open-chat');
    let chatInstance = null;

    openBtn.addEventListener('click', () => {
      if (!chatInstance) {
        chatInstance = CoApisChat.open({
          baseUrl: 'https://your-coapis.com',
          token: 'YOUR_TOKEN',
          sceneId: 'meeting-minutes',
          sceneName: 'Meeting Minutes Assistant',
          onReady: () => console.log('Chat is ready'),
          onMessage: (msg) => console.log('AI:', msg),
        });
      } else {
        chatInstance.close();
        chatInstance.destroy();
        chatInstance = null;
      }
    });
  </script>
</body>
</html>
```

### Complete Example: iframe Embedding

```html
<!DOCTYPE html>
<html>
<head>
  <title>CoApis Chat Demo</title>
  <style>
    #chat-container {
      width: 800px;
      height: 600px;
      border: 1px solid #ddd;
      border-radius: 8px;
      overflow: hidden;
    }
  </style>
</head>
<body>
  <h1>My App</h1>
  <div id="chat-container">
    <iframe 
      src="https://your-coapis.com/chat/embedded?token=YOUR_TOKEN&scene_id=meeting-minutes" 
      width="100%" 
      height="100%"
      style="border: none;"
    />
  </div>

  <script>
    // Listen for messages
    window.addEventListener('message', (event) => {
      if (event.data.type === 'COAPIS_MESSAGE_RECEIVED') {
        console.log('AI reply:', event.data.data.message);
      }
    });
  </script>
</body>
</html>
```

---

## FAQ

### Q: What if the token expires?

A: Listen for the `COAPIS_ERROR` event; when token expiry is detected, re-acquire the token.

```javascript
onError: (err) => {
  if (err.includes('过期')) {  // matches the literal "过期" (expired) in the error message
    // Re-acquire the token
    refreshToken().then(newToken => {
      // Re-initialize the chat
    });
  }
}
```

### Q: How do I customize the style?

A: Styles inside the iframe are controlled by CoApis; you can switch between light and dark modes via the theme parameter. For deep customization, please contact us.

### Q: Which browsers are supported?

A: All modern browsers (Chrome, Firefox, Safari, Edge); IE is not supported.

---

## Contact Us

- Docs: https://your-coapis.com/docs
- Support: support@your-coapis.com
