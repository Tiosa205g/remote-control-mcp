import asyncio, json
from mcp import ClientSession
from mcp.client.sse import sse_client

async def test():
    async with sse_client('http://localhost:8000/sse') as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            result = await session.list_tools()
            has_anyof_null = False
            for tool in result.tools:
                print(f'{tool.name}')
                props = tool.inputSchema.get('properties', {})
                for name, schema in props.items():
                    types = []
                    if 'type' in schema:
                        types.append(schema['type'])
                    if 'anyOf' in schema:
                        for opt in schema['anyOf']:
                            types.append(opt.get('type', '?'))
                        if any(t == 'null' for t in types):
                            has_anyof_null = True
                    print(f'  {name}: {json.dumps(schema)}')
            print(f'\nContains anyOf+null: {has_anyof_null}')
            if has_anyof_null:
                print('WARNING: some schemas still have null union types')
            else:
                print('OK: all schemas use simple types only')

asyncio.run(test())
