import asyncio
import json
from mcp import ClientSession
from mcp.client.sse import sse_client

async def test():
    async with sse_client('http://localhost:8000/sse') as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            result = await session.list_tools()
            for tool in result.tools:
                print(f'=== {tool.name} ===')
                print(f'inputSchema: {json.dumps(tool.inputSchema, indent=2, ensure_ascii=False)}')
                print()

asyncio.run(test())
