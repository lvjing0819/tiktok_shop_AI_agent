"""Reviewed, read-only argv builders. No shell strings or arbitrary options."""
import re
from pathlib import PurePosixPath

VERSION='read-only-v1'
COMMANDS={'cat':'/usr/bin/cat','head':'/usr/bin/head','tail':'/usr/bin/tail','wc':'/usr/bin/wc'}
COUNTS={'lines':'-l','words':'-w','bytes':'-c'}


def validate(arguments):
    if not isinstance(arguments,dict):raise ValueError('Command arguments must be an object')
    command=arguments.get('command')
    if not isinstance(command,str) or command not in COMMANDS:raise ValueError('Command is not allowlisted')
    permitted={'command','file_id'}|({'lines'} if command in ('head','tail') else {'count'} if command=='wc' else set())
    if set(arguments)-permitted or not {'command','file_id'}<=set(arguments):raise ValueError('Command arguments are not allowlisted')
    if not isinstance(arguments['file_id'],str) or not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',arguments['file_id']):raise ValueError('A canonical file ID is required')
    if 'lines' in arguments and (type(arguments['lines']) is not int or not 1<=arguments['lines']<=200):raise ValueError('Line limit must be 1..200')
    if 'count' in arguments and (not isinstance(arguments['count'],str) or arguments['count'] not in COUNTS):raise ValueError('Count mode is not allowlisted')
    return dict(arguments)


def argv(arguments,name):
    args=validate(arguments)
    # The executor derives name from a bound file, never from a user path.
    if not isinstance(name,str) or not re.fullmatch(re.escape(args['file_id'])+r'\.(txt|csv|json|md)',name):raise ValueError('Input name does not match file ID')
    path=str(PurePosixPath('/work/task/inputs')/name)
    command=args['command'];options=[]
    if command in ('head','tail'):options=['-n',str(args.get('lines',40))]
    if command=='wc':options=[COUNTS[args.get('count','lines')]]
    return [COMMANDS[command],*options,'--',path]


def schema():
    base={'command':{'type':'string','enum':list(COMMANDS)},'file_id':{'type':'string','pattern':r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'}}
    choices=[]
    for command in COMMANDS:
        props={**base,'command':{'const':command}}
        if command in ('head','tail'):props['lines']={'type':'integer','minimum':1,'maximum':200}
        if command=='wc':props['count']={'type':'string','enum':list(COUNTS)}
        choices.append({'type':'object','properties':props,'required':['command','file_id'],'additionalProperties':False})
    # Top-level properties let Harness validate unresolved file bindings too;
    # oneOf performs command-specific validation when bindings are resolved.
    return {'type':'object','properties':{**base,'lines':{'type':'integer','minimum':1,'maximum':200},'count':{'type':'string','enum':list(COUNTS)}},'required':['command','file_id'],'additionalProperties':False,'oneOf':choices}
